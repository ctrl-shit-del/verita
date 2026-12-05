"""Postgres implementations of the gateway's storage protocols.

Every tenant-scoped operation runs in a transaction that first sets `verita.tenant_id`,
so row-level security limits it to that tenant's rows even if a query forgets a filter.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from verita_gateway.evidence import GENESIS_HASH, build_record
from verita_gateway.execution import InvalidTransition, NotFound
from verita_gateway.models import EvidenceRecord, ExecutionResult, RequestRecord, RequestState, utcnow

SCHEMA = Path(__file__).with_name("schema.sql")


def migrate(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())


class _Base:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @contextmanager
    def _tx(self, tenant_id: str) -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(self._dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (tenant_id,))
            yield conn


class PostgresEvidenceStore(_Base):
    def append(self, tenant_id: str, kind: str, request_id: str, payload: dict[str, Any]) -> EvidenceRecord:
        with self._tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO evidence_head (tenant_id, seq, head_hash) VALUES (%s, 0, %s) ON CONFLICT DO NOTHING",
                (tenant_id, GENESIS_HASH),
            )
            # Locking the head row serialises appends per tenant, so the chain cannot fork.
            row = conn.execute(
                "SELECT seq, head_hash FROM evidence_head WHERE tenant_id = %s FOR UPDATE", (tenant_id,)
            ).fetchone()
            assert row is not None
            seq, prev = int(row[0]) + 1, str(row[1])
            rec = build_record(tenant_id, seq, kind, request_id, payload, prev)
            conn.execute(
                "INSERT INTO evidence (tenant_id, seq, kind, request_id, payload_hash, prev_hash, hash, ts) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (rec.tenant_id, rec.seq, rec.kind, rec.request_id, rec.payload_hash, rec.prev_hash, rec.hash, rec.ts),
            )
            conn.execute(
                "INSERT INTO evidence_payload (tenant_id, seq, payload) VALUES (%s, %s, %s)",
                (tenant_id, seq, Jsonb(payload)),
            )
            conn.execute(
                "UPDATE evidence_head SET seq = %s, head_hash = %s WHERE tenant_id = %s", (seq, rec.hash, tenant_id)
            )
            return rec

    def records(self, tenant_id: str) -> list[EvidenceRecord]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT tenant_id, seq, kind, request_id, payload_hash, prev_hash, hash, ts "
                "FROM evidence WHERE tenant_id = %s ORDER BY seq",
                (tenant_id,),
            ).fetchall()
        keys = ("tenant_id", "seq", "kind", "request_id", "payload_hash", "prev_hash", "hash", "ts")
        return [EvidenceRecord(**dict(zip(keys, r, strict=True))) for r in rows]

    def payloads(self, tenant_id: str) -> dict[int, dict[str, Any]]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT seq, payload FROM evidence_payload WHERE tenant_id = %s", (tenant_id,)
            ).fetchall()
        return {int(seq): payload for seq, payload in rows}

    def erase_payload(self, tenant_id: str, seq: int) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("DELETE FROM evidence_payload WHERE tenant_id = %s AND seq = %s", (tenant_id, seq))


class PostgresRequestStore(_Base):
    def put(self, record: RequestRecord) -> None:
        t = record.request.tenant_id
        with self._tx(t) as conn:
            conn.execute(
                "INSERT INTO requests (tenant_id, request_id, state, record) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, request_id) DO UPDATE SET state = EXCLUDED.state, "
                "record = EXCLUDED.record, updated_at = now()",
                (t, record.request.request_id, record.state.value, Jsonb(record.model_dump(mode="json"))),
            )

    def get(self, tenant_id: str, request_id: str) -> RequestRecord:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT record FROM requests WHERE tenant_id = %s AND request_id = %s", (tenant_id, request_id)
            ).fetchone()
        if row is None:
            raise NotFound(f"request {request_id} not found")
        return RequestRecord.model_validate(row[0])

    def transition(self, tenant_id: str, request_id: str, allowed: set[RequestState],
                   to: RequestState, **updates: Any) -> RequestRecord:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT record FROM requests WHERE tenant_id = %s AND request_id = %s FOR UPDATE",
                (tenant_id, request_id),
            ).fetchone()
            if row is None:
                raise NotFound(f"request {request_id} not found")
            rec = RequestRecord.model_validate(row[0])
            if rec.state not in allowed:
                raise InvalidTransition(f"request {request_id} is {rec.state.value}; cannot move to {to.value}")
            new = rec.model_copy(update={"state": to, "updated_at": utcnow(), **updates})
            conn.execute(
                "UPDATE requests SET state = %s, record = %s, updated_at = now() "
                "WHERE tenant_id = %s AND request_id = %s",
                (to.value, Jsonb(new.model_dump(mode="json")), tenant_id, request_id),
            )
            return new

    def list(self, tenant_id: str, states: set[RequestState] | None = None, limit: int = 200) -> list[RequestRecord]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT record FROM requests WHERE tenant_id = %s AND (%s::text[] IS NULL OR state = ANY(%s::text[])) "
                "ORDER BY updated_at DESC LIMIT %s",
                (tenant_id, [s.value for s in states] if states else None,
                 [s.value for s in states] if states else None, limit),
            ).fetchall()
        return [RequestRecord.model_validate(r[0]) for r in rows]

    def get_idempotent(self, tenant_id: str, key: str) -> tuple[str, ExecutionResult] | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT request_id, result FROM idempotency WHERE tenant_id = %s AND key = %s", (tenant_id, key)
            ).fetchone()
        return None if row is None else (str(row[0]), ExecutionResult.model_validate(row[1]))

    def put_idempotent(self, tenant_id: str, key: str, request_id: str, result: ExecutionResult) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO idempotency (tenant_id, key, request_id, result) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (tenant_id, key, request_id, Jsonb(result.model_dump(mode="json"))),
            )


class PostgresNonceStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def consume(self, jti: str, exp: int) -> bool:
        with psycopg.connect(self._dsn) as conn, conn.transaction():
            conn.execute("DELETE FROM token_nonces WHERE exp < %s", (int(time.time()),))
            row = conn.execute(
                "INSERT INTO token_nonces (jti, exp) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING jti", (jti, exp)
            ).fetchone()
        return row is not None

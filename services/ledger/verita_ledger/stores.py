"""Postgres implementations of the gateway's storage protocols.

Every tenant-scoped operation runs in a transaction that first sets `verita.tenant_id`,
so row-level security limits it to that tenant's rows even if a query forgets a filter.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from verita_gateway.approvers import ApproverSettings
from verita_gateway.evidence import GENESIS_HASH, build_record
from verita_gateway.execution import GatewayError, InvalidTransition, NotFound, TargetTaken
from verita_gateway.governance import GovernanceState, PublishedPolicy
from verita_gateway.models import (
    HOLDING_STATES,
    EvidenceRecord,
    ExecutionResult,
    RequestRecord,
    RequestState,
    utcnow,
)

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

    def create(self, record: RequestRecord) -> RequestRecord | None:
        t, rid, key = record.request.tenant_id, record.request.request_id, record.exclusive_key
        for _ in range(5):
            with self._tx(t) as conn:  # the unique index decides; a concurrent insert of the same target waits here
                cur = conn.execute(
                    "INSERT INTO requests (tenant_id, request_id, state, record, exclusive_key) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    (t, rid, record.state.value, Jsonb(record.model_dump(mode="json")), key))
                if cur.rowcount == 1:
                    return None
                if conn.execute("SELECT 1 FROM requests WHERE tenant_id = %s AND request_id = %s", (t, rid)).fetchone():
                    raise InvalidTransition(f"request id {rid} was already used")
            if key and (holder := self.holder(t, key)) is not None:
                return holder
        raise GatewayError("the target is busy; try again")  # it kept closing and reopening between the two queries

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
            try:
                conn.execute(
                    "UPDATE requests SET state = %s, record = %s, exclusive_key = %s, updated_at = now() "
                    "WHERE tenant_id = %s AND request_id = %s",
                    (to.value, Jsonb(new.model_dump(mode="json")), new.exclusive_key, tenant_id, request_id),
                )
            except psycopg.errors.UniqueViolation as exc:  # raising rolls the transaction back
                raise TargetTaken(f"another open request holds the target of {request_id}") from exc
            return new

    def holder(self, tenant_id: str, exclusive_key: str) -> RequestRecord | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT record FROM requests WHERE tenant_id = %s AND exclusive_key = %s AND state = ANY(%s)",
                (tenant_id, exclusive_key, [s.value for s in HOLDING_STATES])).fetchone()
        return RequestRecord.model_validate(row[0]) if row else None

    def for_target(self, tenant_id: str, action: str, arg: str, value: str,
                   states: Collection[RequestState]) -> list[RequestRecord]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT record FROM requests WHERE tenant_id = %s AND record->'request'->>'action' = %s "
                "AND state = ANY(%s) AND lower(btrim(record->'request'->'args'->>%s, E' \\t\\r\\n')) = lower(%s)",
                (tenant_id, action, [s.value for s in states], arg, value.strip())).fetchall()
        return [RequestRecord.model_validate(r[0]) for r in rows]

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


class PostgresWebhookEvents(_Base):
    """Which events from a provider were already handled, across servers and restarts (verita_connectors.webhooks)."""

    def __init__(self, dsn: str, *, busy_seconds: int = 300) -> None:
        super().__init__(dsn)
        self._busy = busy_seconds

    def claim(self, tenant_id: str, provider: str, event_id: str, body_sha256: str) -> str:
        with self._tx(tenant_id) as conn:
            cur = conn.execute(
                "INSERT INTO webhook_events (tenant_id, provider, event_id, body_sha256) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING", (tenant_id, provider, event_id or None, body_sha256))
            if cur.rowcount == 1:
                return "new"
            seen = conn.execute(
                "SELECT done FROM webhook_events WHERE tenant_id = %s AND provider = %s "
                "AND (body_sha256 = %s OR event_id = %s)", (tenant_id, provider, body_sha256, event_id)).fetchall()
            if any(r[0] for r in seen):
                return "done"
            cur = conn.execute(  # whoever had it is gone, so take it over
                "UPDATE webhook_events SET claimed_at = now() WHERE tenant_id = %s AND provider = %s "
                "AND body_sha256 = %s AND NOT done AND claimed_at < now() - make_interval(secs => %s)",
                (tenant_id, provider, body_sha256, self._busy))
            return "new" if cur.rowcount == 1 else "busy"

    def finish(self, tenant_id: str, provider: str, body_sha256: str) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("UPDATE webhook_events SET done = true WHERE tenant_id = %s AND provider = %s "
                         "AND body_sha256 = %s", (tenant_id, provider, body_sha256))

    def release(self, tenant_id: str, provider: str, body_sha256: str) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("DELETE FROM webhook_events WHERE tenant_id = %s AND provider = %s AND body_sha256 = %s "
                         "AND NOT done", (tenant_id, provider, body_sha256))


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


class PostgresGovernanceStore(_Base):
    """Kill switch and published policies, shared by every gateway instance."""

    def state(self, tenant_id: str) -> GovernanceState:
        with self._tx(tenant_id) as conn:
            killed = conn.execute("SELECT action FROM kill_switch WHERE tenant_id = %s", (tenant_id,)).fetchall()
            row = conn.execute("SELECT epoch FROM governance_epoch WHERE tenant_id = %s", (tenant_id,)).fetchone()
        return GovernanceState(frozenset(r[0] for r in killed), int(row[0]) if row else 0)

    def set_killed(self, tenant_id: str, action: str, on: bool, by: str) -> None:
        with self._tx(tenant_id) as conn:
            if on:
                conn.execute("INSERT INTO kill_switch (tenant_id, action, set_by) VALUES (%s, %s, %s) "
                             "ON CONFLICT (tenant_id, action) DO NOTHING", (tenant_id, action, by))
            else:
                conn.execute("DELETE FROM kill_switch WHERE tenant_id = %s AND action = %s", (tenant_id, action))

    def published(self, tenant_id: str) -> list[PublishedPolicy]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (action) action, version, content_hash, source, published_by "
                "FROM published_policies WHERE tenant_id = %s ORDER BY action, seq DESC", (tenant_id,)).fetchall()
        return [PublishedPolicy(*r) for r in rows]

    def publish(self, tenant_id: str, policy: PublishedPolicy) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO published_policies (tenant_id, action, version, content_hash, source, published_by) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (tenant_id, policy.action, policy.version, policy.content_hash, policy.source, policy.published_by))
            conn.execute("INSERT INTO governance_epoch (tenant_id, epoch) VALUES (%s, 1) ON CONFLICT (tenant_id) "
                         "DO UPDATE SET epoch = governance_epoch.epoch + 1", (tenant_id,))

    def approvers(self, tenant_id: str) -> ApproverSettings | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT version, doc FROM approver_settings WHERE tenant_id = %s "
                               "ORDER BY version DESC LIMIT 1", (tenant_id,)).fetchone()
        return ApproverSettings(version=row[0], **row[1]) if row else None

    def publish_approvers(self, tenant_id: str, settings: ApproverSettings, *, by: str,
                          proposal: dict[str, Any] | None = None) -> bool:
        doc = {k: v for k, v in asdict(settings).items() if k != "version"}
        with self._tx(tenant_id) as conn:
            if proposal is not None:  # locked, so it can't be withdrawn or published twice meanwhile
                row = conn.execute("SELECT status FROM approver_proposals WHERE tenant_id = %s AND id = %s FOR UPDATE",
                                   (tenant_id, proposal["id"])).fetchone()
                if row is None or row[0] != "open":
                    return False
            cur = conn.execute("INSERT INTO approver_settings (tenant_id, version, doc, published_by) "
                               "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                               (tenant_id, settings.version, Jsonb(doc), by))
            if cur.rowcount != 1:
                return False
            if proposal is not None:
                conn.execute("UPDATE approver_proposals SET status = %s, doc = %s WHERE tenant_id = %s AND id = %s",
                             (proposal["status"], Jsonb(proposal), tenant_id, proposal["id"]))
        return True

    def approver_proposals(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM approver_proposals WHERE tenant_id = %s ORDER BY created_at DESC",
                                (tenant_id,)).fetchall()
        return [dict(r[0]) for r in rows]

    def save_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("INSERT INTO approver_proposals (tenant_id, id, status, doc) VALUES (%s, %s, %s, %s)",
                         (tenant_id, proposal["id"], proposal["status"], Jsonb(proposal)))

    def close_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> bool:
        with self._tx(tenant_id) as conn:
            cur = conn.execute("UPDATE approver_proposals SET status = %s, doc = %s "
                               "WHERE tenant_id = %s AND id = %s AND status = 'open'",
                               (proposal["status"], Jsonb(proposal), tenant_id, proposal["id"]))
            return cur.rowcount == 1

    def saw_reviewer(self, tenant_id: str, person: str) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("INSERT INTO reviewers_seen (tenant_id, person) VALUES (%s, %s) "
                         "ON CONFLICT (tenant_id, person) DO UPDATE SET seen_at = now()", (tenant_id, person))

    def reviewers_since(self, tenant_id: str, since: datetime) -> set[str]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT person FROM reviewers_seen WHERE tenant_id = %s AND seen_at >= %s",
                                (tenant_id, since)).fetchall()
        return {str(r[0]) for r in rows}


class PostgresDocStore(_Base):
    """Small JSON documents keyed by id per tenant (used for policy proposals)."""

    def put(self, tenant_id: str, doc_id: str, status: str, doc: dict[str, Any]) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO policy_proposals (tenant_id, id, status, doc) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, id) DO UPDATE SET status = EXCLUDED.status, doc = EXCLUDED.doc",
                (tenant_id, doc_id, status, Jsonb(doc)))

    def get(self, tenant_id: str, doc_id: str) -> dict[str, Any] | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT doc FROM policy_proposals WHERE tenant_id = %s AND id = %s",
                               (tenant_id, doc_id)).fetchone()
        return dict(row[0]) if row else None

    def for_tenant(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM policy_proposals WHERE tenant_id = %s ORDER BY created_at DESC",
                                (tenant_id,)).fetchall()
        return [dict(r[0]) for r in rows]

"""Case and shadow-decision storage: in memory for development, Postgres (row-level security) in production."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from .models import Case


class ShadowRecord(BaseModel):
    case_id: str
    rail: str
    scenario: str
    band: str
    recommended: str
    decided: str
    decided_by: str
    reason: str
    at: str

    @property
    def agreed(self) -> bool:
        return self.recommended == self.decided

    @property
    def error(self) -> str | None:
        """Which way the recommendation was wrong, judged by the person's decision."""
        if self.agreed:
            return None
        if self.recommended == "reverse_payment" and self.decided == "reject_dispute":
            return "would_have_paid_wrongly"  # the costly kind for the institution
        if self.recommended == "reject_dispute" and self.decided == "reverse_payment":
            return "would_have_rejected_wrongly"  # the costly kind for the customer
        return "unsure"  # the person wanted a closer look or another step: counts against agreement only


class AuditSample(BaseModel):
    """An automatic decision picked for review by a person afterwards."""

    request_id: str
    case_id: str
    rail: str
    scenario: str
    band: str
    amount_paise: int | None = None
    recommended: str
    clause: str  # the earned-autonomy clause that let it run
    promotion: str  # policy version that introduced the clause
    because: str  # share | amount
    at: str


class AuditRecord(ShadowRecord):
    """A person's verdict on a sampled automatic decision; same error directions as shadow mode."""

    request_id: str
    clause: str
    promotion: str
    because: str
    amount_paise: int | None = None


class CaseStore(Protocol):
    def get(self, tenant_id: str, case_id: str) -> Case | None: ...

    def by_utr(self, tenant_id: str, utr: str) -> Case | None: ...

    def save(self, case: Case) -> None: ...

    def cases(self, tenant_id: str) -> list[Case]: ...

    def add_shadow(self, tenant_id: str, record: ShadowRecord) -> None: ...

    def shadow(self, tenant_id: str) -> list[ShadowRecord]: ...

    def add_audit_sample(self, tenant_id: str, sample: AuditSample) -> None: ...

    def audit_samples(self, tenant_id: str) -> list[AuditSample]: ...

    def add_audit(self, tenant_id: str, record: AuditRecord) -> bool:
        """False when this decision already has a review; the first one stands."""

    def audits(self, tenant_id: str) -> list[AuditRecord]: ...


class InMemoryCaseStore:
    def __init__(self) -> None:
        self._cases: dict[tuple[str, str], Case] = {}
        self._shadow: dict[str, list[ShadowRecord]] = {}
        self._samples: dict[str, dict[str, AuditSample]] = {}
        self._audits: dict[str, dict[str, AuditRecord]] = {}
        self._lock = threading.Lock()

    def get(self, tenant_id: str, case_id: str) -> Case | None:
        with self._lock:
            c = self._cases.get((tenant_id, case_id))
            return c.model_copy(deep=True) if c else None

    def by_utr(self, tenant_id: str, utr: str) -> Case | None:
        with self._lock:
            c = next((c for (t, _), c in self._cases.items() if t == tenant_id and c.utr == utr), None)
            return c.model_copy(deep=True) if c else None

    def save(self, case: Case) -> None:
        with self._lock:
            self._cases[(case.tenant_id, case.case_id)] = case.model_copy(deep=True)

    def cases(self, tenant_id: str) -> list[Case]:
        with self._lock:
            return [c.model_copy(deep=True) for (t, _), c in self._cases.items() if t == tenant_id]

    def add_shadow(self, tenant_id: str, record: ShadowRecord) -> None:
        with self._lock:
            self._shadow.setdefault(tenant_id, []).append(record)

    def shadow(self, tenant_id: str) -> list[ShadowRecord]:
        with self._lock:
            return list(self._shadow.get(tenant_id, []))

    def add_audit_sample(self, tenant_id: str, sample: AuditSample) -> None:
        with self._lock:
            self._samples.setdefault(tenant_id, {}).setdefault(sample.request_id, sample)

    def audit_samples(self, tenant_id: str) -> list[AuditSample]:
        with self._lock:
            return list(self._samples.get(tenant_id, {}).values())

    def add_audit(self, tenant_id: str, record: AuditRecord) -> bool:
        with self._lock:
            mine = self._audits.setdefault(tenant_id, {})
            return mine.setdefault(record.request_id, record) is record

    def audits(self, tenant_id: str) -> list[AuditRecord]:
        with self._lock:
            return list(self._audits.get(tenant_id, {}).values())


SCHEMA = Path(__file__).with_name("schema.sql")


def migrate(admin_dsn: str) -> None:
    import psycopg

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SCHEMA.read_text(encoding="utf-8"))


class PostgresCaseStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @contextmanager
    def _tx(self, tenant_id: str) -> Iterator[Any]:
        import psycopg

        with psycopg.connect(self._dsn) as conn, conn.transaction():
            conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (tenant_id,))
            yield conn

    def get(self, tenant_id: str, case_id: str) -> Case | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT doc FROM dispute_cases WHERE tenant_id = %s AND case_id = %s",
                               (tenant_id, case_id)).fetchone()
        return Case.model_validate(row[0]) if row else None

    def by_utr(self, tenant_id: str, utr: str) -> Case | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT doc FROM dispute_cases WHERE tenant_id = %s AND utr = %s",
                               (tenant_id, utr)).fetchone()
        return Case.model_validate(row[0]) if row else None

    def save(self, case: Case) -> None:
        from psycopg.types.json import Jsonb

        with self._tx(case.tenant_id) as conn:
            conn.execute(
                "INSERT INTO dispute_cases (tenant_id, case_id, utr, status, due, doc) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, case_id) DO UPDATE SET status = EXCLUDED.status, due = EXCLUDED.due, "
                "doc = EXCLUDED.doc",
                (case.tenant_id, case.case_id, case.utr, case.status.value,
                 case.deadline.due if case.deadline else None, Jsonb(case.model_dump(mode="json"))))

    def cases(self, tenant_id: str) -> list[Case]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM dispute_cases WHERE tenant_id = %s ORDER BY due NULLS LAST",
                                (tenant_id,)).fetchall()
        return [Case.model_validate(r[0]) for r in rows]

    def add_shadow(self, tenant_id: str, record: ShadowRecord) -> None:
        from psycopg.types.json import Jsonb

        with self._tx(tenant_id) as conn:
            conn.execute("INSERT INTO dispute_shadow (tenant_id, case_id, doc) VALUES (%s, %s, %s)",
                         (tenant_id, record.case_id, Jsonb(record.model_dump())))

    def shadow(self, tenant_id: str) -> list[ShadowRecord]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM dispute_shadow WHERE tenant_id = %s ORDER BY seq",
                                (tenant_id,)).fetchall()
        return [ShadowRecord.model_validate(r[0]) for r in rows]

    def _add_audit_row(self, tenant_id: str, kind: str, request_id: str, doc: dict[str, Any]) -> bool:
        from psycopg.types.json import Jsonb

        with self._tx(tenant_id) as conn:
            cur = conn.execute("INSERT INTO dispute_audit (tenant_id, kind, request_id, doc) VALUES (%s, %s, %s, %s) "
                               "ON CONFLICT (tenant_id, kind, request_id) DO NOTHING",
                               (tenant_id, kind, request_id, Jsonb(doc)))
            return bool(cur.rowcount == 1)

    def _audit_rows(self, tenant_id: str, kind: str) -> list[dict[str, Any]]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM dispute_audit WHERE tenant_id = %s AND kind = %s ORDER BY seq",
                                (tenant_id, kind)).fetchall()
        return [r[0] for r in rows]

    def add_audit_sample(self, tenant_id: str, sample: AuditSample) -> None:
        self._add_audit_row(tenant_id, "sample", sample.request_id, sample.model_dump())

    def audit_samples(self, tenant_id: str) -> list[AuditSample]:
        return [AuditSample.model_validate(d) for d in self._audit_rows(tenant_id, "sample")]

    def add_audit(self, tenant_id: str, record: AuditRecord) -> bool:
        return self._add_audit_row(tenant_id, "review", record.request_id, record.model_dump())

    def audits(self, tenant_id: str) -> list[AuditRecord]:
        return [AuditRecord.model_validate(d) for d in self._audit_rows(tenant_id, "review")]

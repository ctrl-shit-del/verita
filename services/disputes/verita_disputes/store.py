"""Case and shadow-decision storage: in memory for development, Postgres (row-level security) in production."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from .models import Case, Notice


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

    def add_notice(self, notice: Notice) -> bool:
        """False when this message is already there."""

    def notices(self, tenant_id: str, case_id: str) -> list[Notice]: ...

    def claim_notice(self, tenant_id: str, now: datetime, lease: timedelta) -> Notice | None:
        """The oldest message that is due, marked as being sent. No two callers get the same one."""

    def save_notice(self, notice: Notice) -> None: ...


class InMemoryCaseStore:
    def __init__(self) -> None:
        self._cases: dict[tuple[str, str], Case] = {}
        self._shadow: dict[str, list[ShadowRecord]] = {}
        self._samples: dict[str, dict[str, AuditSample]] = {}
        self._audits: dict[str, dict[str, AuditRecord]] = {}
        self._notices: dict[tuple[str, str, str], Notice] = {}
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

    def add_notice(self, notice: Notice) -> bool:
        with self._lock:
            key = (notice.tenant_id, notice.case_id, notice.id)
            if key in self._notices:
                return False
            self._notices[key] = notice.model_copy()
            return True

    def notices(self, tenant_id: str, case_id: str) -> list[Notice]:
        with self._lock:
            return [n.model_copy() for (t, c, _), n in self._notices.items() if (t, c) == (tenant_id, case_id)]

    def claim_notice(self, tenant_id: str, now: datetime, lease: timedelta) -> Notice | None:
        with self._lock:
            return next((n.model_copy() for (t, _, _), n in self._notices.items()
                         if t == tenant_id and n.claim(now, lease)), None)

    def save_notice(self, notice: Notice) -> None:
        with self._lock:
            self._notices[(notice.tenant_id, notice.case_id, notice.id)] = notice.model_copy()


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

    def add_notice(self, notice: Notice) -> bool:
        from psycopg.types.json import Jsonb

        with self._tx(notice.tenant_id) as conn:
            cur = conn.execute(
                "INSERT INTO dispute_notices (tenant_id, case_id, notice_id, state, next_at, doc) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, case_id, notice_id) DO NOTHING",
                (notice.tenant_id, notice.case_id, notice.id, notice.state.value, notice.next_at,
                 Jsonb(notice.model_dump(mode="json"))))
            return bool(cur.rowcount == 1)

    def notices(self, tenant_id: str, case_id: str) -> list[Notice]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT doc FROM dispute_notices WHERE tenant_id = %s AND case_id = %s ORDER BY seq",
                                (tenant_id, case_id)).fetchall()
        return [Notice.model_validate(r[0]) for r in rows]

    def claim_notice(self, tenant_id: str, now: datetime, lease: timedelta) -> Notice | None:
        with self._tx(tenant_id) as conn:
            while True:
                row = conn.execute(
                    "SELECT doc FROM dispute_notices WHERE tenant_id = %s AND ((state = 'queued' AND next_at <= %s) "
                    "OR (state = 'sending' AND claimed_at < %s)) ORDER BY seq LIMIT 1 FOR UPDATE SKIP LOCKED",
                    (tenant_id, now, now - lease)).fetchone()
                if row is None:
                    return None
                notice = Notice.model_validate(row[0])
                mine = notice.claim(now, lease)
                self._put_notice(conn, notice)
                if mine:
                    return notice

    def save_notice(self, notice: Notice) -> None:
        with self._tx(notice.tenant_id) as conn:
            self._put_notice(conn, notice)

    @staticmethod
    def _put_notice(conn: Any, notice: Notice) -> None:
        from psycopg.types.json import Jsonb

        conn.execute("UPDATE dispute_notices SET state = %s, next_at = %s, claimed_at = %s, doc = %s "
                     "WHERE tenant_id = %s AND case_id = %s AND notice_id = %s",
                     (notice.state.value, notice.next_at, notice.claimed_at, Jsonb(notice.model_dump(mode="json")),
                      notice.tenant_id, notice.case_id, notice.id))

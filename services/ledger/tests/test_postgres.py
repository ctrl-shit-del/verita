"""Integration tests against a real Postgres.

Set VERITA_TEST_ADMIN_DSN (a role that can create tables and roles) and optionally
VERITA_TEST_APP_DSN (the verita_app role). Skipped when no database is reachable.
"""

from __future__ import annotations

import os
import threading
import uuid
from typing import Any

import psycopg
import pytest

from verita_gateway import (
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InvalidTransition,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
    verify_chain,
)
from verita_ledger import PostgresEvidenceStore, PostgresNonceStore, PostgresRequestStore, migrate

ADMIN = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
APP = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")


def _reachable() -> bool:
    try:
        with psycopg.connect(ADMIN, connect_timeout=2):
            return True
    except psycopg.OperationalError:
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="no Postgres available")


@pytest.fixture(scope="module", autouse=True)
def schema() -> None:
    migrate(ADMIN)


def tenant() -> str:
    return f"t_{uuid.uuid4().hex[:8]}"


def test_append_and_verify() -> None:
    ev, t = PostgresEvidenceStore(APP), tenant()
    for i in range(5):
        ev.append(t, "decision", f"r{i}", {"i": i})
    assert verify_chain(ev.records(t), ev.payloads(t)).ok


def test_fifty_concurrent_writers_never_fork() -> None:
    ev, t = PostgresEvidenceStore(APP), tenant()
    errors: list[BaseException] = []

    def write(i: int) -> None:
        try:
            ev.append(t, "decision", f"r{i}", {"i": i})
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(50)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    recs = ev.records(t)
    assert [r.seq for r in recs] == list(range(1, 51))
    assert verify_chain(recs, ev.payloads(t)).ok


def test_row_level_security_isolates_tenants() -> None:
    ev = PostgresEvidenceStore(APP)
    a, b = tenant(), tenant()
    ev.append(a, "decision", "r1", {"secret": "a"})
    ev.append(b, "decision", "r1", {"secret": "b"})
    with psycopg.connect(APP) as conn, conn.transaction():
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (a,))
        rows = conn.execute("SELECT tenant_id FROM evidence_payload WHERE tenant_id = %s", (b,)).fetchall()
        assert rows == []  # tenant a cannot see tenant b even when asking explicitly
    with psycopg.connect(APP) as conn, conn.transaction():
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (a,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO evidence_payload (tenant_id, seq, payload) VALUES (%s, 99, '{}')", (b,)
            )


def test_app_role_cannot_rewrite_evidence() -> None:
    ev, t = PostgresEvidenceStore(APP), tenant()
    ev.append(t, "decision", "r1", {"i": 1})
    with psycopg.connect(APP) as conn, conn.transaction():
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (t,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE evidence SET kind = 'approved' WHERE tenant_id = %s", (t,))


def test_tampering_by_admin_is_detected() -> None:
    ev, t = PostgresEvidenceStore(APP), tenant()
    for i in range(3):
        ev.append(t, "decision", f"r{i}", {"amount": 100 + i})
    with psycopg.connect(ADMIN) as conn:
        conn.execute("UPDATE evidence_payload SET payload = '{\"amount\": 1}' WHERE tenant_id = %s AND seq = 2", (t,))
    report = verify_chain(ev.records(t), ev.payloads(t))
    assert not report.ok and report.first_bad_seq == 2


class Conn:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        self.calls += 1
        return ExecutionResult(ok=True, reference="ref_1")


def test_gateway_on_postgres_end_to_end() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    reg = PolicyRegistry.from_directory(root / "policies" / "fintech")
    t = tenant()
    signer = TokenSigner()
    conn = Conn()
    gw = Gateway(
        registries={t: reg}, store=PostgresRequestStore(APP), evidence=PostgresEvidenceStore(APP),
        signer=signer, verifier=TokenVerifier(signer.public_key, PostgresNonceStore(APP)),
        connectors={"refund_payment": conn},
    )
    ctx = {"profile": {"standing": "good"}, "history": {"refunds_30d": 0, "payment_amount": 20000}}
    out = gw.decide(DecisionRequest(tenant_id=t, action="refund_payment",
                                    args={"payment_id": "pay_1", "amount": 15000}, context=ctx))
    rid = out.decision.request_id
    token = gw.approve(t, rid, approver="maya@lender", reason="duplicate charge confirmed")
    with pytest.raises(InvalidTransition):
        gw.approve(t, rid, approver="maya@lender", reason="again")
    assert gw.execute(t, rid, token=token, idempotency_key="k").ok
    assert gw.execute(t, rid, token=token, idempotency_key="k").ok
    assert conn.calls == 1
    ev = PostgresEvidenceStore(APP)
    assert [r.kind for r in ev.records(t)] == ["decision", "approved", "execution"]
    assert verify_chain(ev.records(t), ev.payloads(t)).ok


@pytest.mark.parametrize("called", [False, True])
def test_a_dead_attempt_is_settled_after_a_restart(called: bool) -> None:
    from datetime import timedelta
    from pathlib import Path

    from verita_gateway import RequestState

    reg = PolicyRegistry.from_directory(Path(__file__).resolve().parents[3] / "policies" / "fintech")
    t, signer, conn = tenant(), TokenSigner(), Conn()

    def server(stall_after: timedelta) -> Gateway:
        return Gateway(registries={t: reg}, store=PostgresRequestStore(APP), evidence=PostgresEvidenceStore(APP),
                       signer=signer, verifier=TokenVerifier(signer.public_key, PostgresNonceStore(APP)),
                       connectors={"refund_payment": conn}, stall_after=stall_after)

    gw = server(timedelta(minutes=10))
    out = gw.decide(DecisionRequest(
        tenant_id=t, action="refund_payment", args={"payment_id": "pay_1", "amount": 100},
        context={"profile": {"standing": "good"}, "history": {"refunds_30d": 0, "payment_amount": 20000}}))
    rid = out.decision.request_id
    marks = {"connector_called_at": gw.get(t, rid).updated_at} if called else {}
    PostgresRequestStore(APP).transition(t, rid, {RequestState.AUTHORIZED}, RequestState.EXECUTING,
                                         idempotency_key="k", **marks)
    assert gw.recover_stalled(t) == []
    restarted = server(timedelta(0))
    (rec,) = restarted.recover_stalled(t)
    assert rec.state is (RequestState.NEEDS_RECONCILIATION if called else RequestState.BLOCKED)
    assert restarted.execute(t, rid, token=out.token or "", idempotency_key="k") == rec.result and conn.calls == 0
    ev = PostgresEvidenceStore(APP)
    assert len(ev.records(t)) == 2 and verify_chain(ev.records(t), ev.payloads(t)).ok

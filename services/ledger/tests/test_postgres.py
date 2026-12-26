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
    ApproverError,
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InvalidTransition,
    PolicyRegistry,
    ProviderReversal,
    RequestState,
    TokenSigner,
    TokenVerifier,
    verify_chain,
)
from verita_ledger import (
    PostgresEvidenceStore,
    PostgresGovernanceStore,
    PostgresNonceStore,
    PostgresRequestStore,
    PostgresWebhookEvents,
    migrate,
)

ADMIN = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
APP = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")

NO_REFUNDS = {"refunds_30d": 0, "payment_amount": 20000}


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


class AsAsked:
    """Stands in for the tenant's own system: it confirms whatever the request says."""

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        return dict(request.context)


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
        connectors={"refund_payment": conn}, context_provider=AsAsked(),
    )
    ctx = {"profile": {"standing": "good"}, "history": dict(NO_REFUNDS)}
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
                       connectors={"refund_payment": conn}, context_provider=AsAsked(), stall_after=stall_after)

    gw = server(timedelta(minutes=10))
    out = gw.decide(DecisionRequest(
        tenant_id=t, action="refund_payment", args={"payment_id": "pay_1", "amount": 100},
        context={"profile": {"standing": "good"}, "history": dict(NO_REFUNDS)}))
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


# ---- one open request per target -----------------------------------------------------------
def refund_gateway(t: str, conn: Any = None) -> Gateway:
    from pathlib import Path

    reg = PolicyRegistry.from_directory(Path(__file__).resolve().parents[3] / "policies" / "fintech")
    signer = TokenSigner()
    return Gateway(registries={t: reg}, store=PostgresRequestStore(APP), evidence=PostgresEvidenceStore(APP),
                   signer=signer, verifier=TokenVerifier(signer.public_key, PostgresNonceStore(APP)),
                   connectors={"refund_payment": conn or Conn()}, context_provider=AsAsked())


def refund_request(t: str, payment: str = "pay_1", **kw: Any) -> DecisionRequest:
    return DecisionRequest(tenant_id=t, action="refund_payment", args={"payment_id": payment, "amount": 100}, context={
        "profile": {"standing": "good"}, "history": dict(NO_REFUNDS)}, **kw)


def test_concurrent_decides_for_one_target_give_one_actionable_request() -> None:
    t, n = tenant(), 12
    gateways = [refund_gateway(t) for _ in range(n)]  # as many servers
    start, outs = threading.Barrier(n), []

    def decide(gw: Gateway) -> None:
        start.wait()
        outs.append(gw.decide(refund_request(t)))

    threads = [threading.Thread(target=decide, args=(g,)) for g in gateways]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(outs) == n and sum(o.token is not None for o in outs) == 1 and sum(o.repeat for o in outs) == n - 1
    assert len({o.decision.request_id for o in outs}) == 1 and len(gateways[0].list_requests(t)) == 1


def test_target_is_released_when_the_request_closes_and_is_per_tenant() -> None:
    from verita_gateway import RequestState

    class Refuses:
        def execute(self, action: str, args: dict[str, Any], key: str) -> ExecutionResult:
            return ExecutionResult(ok=False, error="declined")

    t = tenant()
    gw = refund_gateway(t, Refuses())
    first = gw.decide(refund_request(t))
    assert gw.decide(refund_request(t)).repeat and not gw.decide(refund_request(t, "pay_2")).repeat
    assert not refund_gateway(o := tenant()).decide(refund_request(o)).repeat
    gw.execute(t, first.decision.request_id, token=first.token or "", idempotency_key="k")
    assert gw.get(t, first.decision.request_id).state is RequestState.FAILED
    assert gw.decide(refund_request(t)).token


def test_request_ids_cannot_be_reused() -> None:
    t = tenant()
    gw = refund_gateway(t)
    gw.decide(refund_request(t, request_id="mine"))
    with pytest.raises(InvalidTransition, match="already used"):
        gw.decide(refund_request(t, "pay_2", request_id="mine"))


def test_index_covers_exactly_the_holding_states() -> None:
    import re

    from verita_gateway.models import HOLDING_STATES

    with psycopg.connect(ADMIN) as conn:
        row = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'requests_one_open_per_target'").fetchone()
    assert row and set(re.findall(r"'([a-z_]+)'", row[0])) == {s.value for s in HOLDING_STATES}


# ---- approval limits -----------------------------------------------------------------------
def limit_gateway(t: str, seed: dict[str, float] | None = None) -> Gateway:
    signer = TokenSigner()
    return Gateway(registries={t: PolicyRegistry()}, store=PostgresRequestStore(APP),
                   evidence=PostgresEvidenceStore(APP), signer=signer, approval_limits=seed,
                   verifier=TokenVerifier(signer.public_key, PostgresNonceStore(APP)),
                   governance=PostgresGovernanceStore(APP))


def test_a_limit_change_reaches_other_servers_and_survives_a_restart() -> None:
    t = tenant()
    a, b = limit_gateway(t, {"maya": 100}), limit_gateway(t, {"maya": 100})
    assert b.approvers.settings(t).limits == {"maya": 100}
    p = a.approvers.propose_limit(t, "maya", 500, proposer="ravi", note="x")
    assert b.approvers.publish(t, p.id, approver="neha", reason="ok").version == 2
    assert a.approvers.settings(t).limits == {"maya": 500}
    restarted = limit_gateway(t, {"maya": 9_999_999})  # changed configuration is ignored now
    assert restarted.approvers.settings(t).limits == {"maya": 500}
    kinds = [r.kind for r in PostgresEvidenceStore(APP).records(t)]
    assert kinds.count("limits_seeded") == 1 and kinds[-1] == "limit_published"


def test_one_proposal_published_by_many_at_once_counts_once() -> None:
    t, n = tenant(), 8
    gateways = [limit_gateway(t, {"maya": 100}) for _ in range(n)]
    p = gateways[0].approvers.propose_limit(t, "maya", 500, proposer="ravi", note="x")
    start, results = threading.Barrier(n), []

    def publish(i: int) -> None:
        start.wait()
        try:
            results.append(gateways[i].approvers.publish(t, p.id, approver=f"admin{i}", reason="ok").version)
        except ApproverError:
            results.append(0)

    threads = [threading.Thread(target=publish, args=(i,)) for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(results) == [0] * (n - 1) + [2]


def test_limits_are_isolated_per_tenant_and_history_is_append_only() -> None:
    t, other = tenant(), tenant()
    g = limit_gateway(t, {"maya": 100})
    g.approvers.propose_limit(t, "maya", 500, proposer="ravi", note="x")
    with psycopg.connect(APP) as conn:
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (other,))
        for table in ("approver_settings", "approver_proposals"):
            assert conn.execute(f"SELECT 1 FROM {table} WHERE tenant_id = %s", (t,)).fetchone() is None
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE approver_settings SET doc = '{}'")


def test_break_glass_and_sign_ins_are_shared_between_servers_and_isolated() -> None:
    t, other = tenant(), tenant()
    a, b = limit_gateway(t, {"junior": 50}), limit_gateway(t, {"junior": 50})
    p = a.approvers.propose_break_glass(t, "maya", proposer="ravi", note="x")
    b.approvers.publish(t, p.id, approver="neha", reason="ok")
    now = a.approvers.settings(t)
    assert now.break_glass == "maya" and now.limits == {"junior": 50}
    p = a.approvers.propose_trust_caller_facts(t, True, proposer="ravi", note="x")
    b.approvers.publish(t, p.id, approver="neha", reason="ok")
    now = limit_gateway(t).approvers.settings(t)
    assert now.trust_caller_facts and now.break_glass == "maya" and not now.assistant_money
    p = a.approvers.propose_assistant_money(t, True, proposer="ravi", note="x")
    b.approvers.publish(t, p.id, approver="neha", reason="ok")
    now = limit_gateway(t).approvers.settings(t)
    assert now.assistant_money and now.trust_caller_facts  # every server sees it at once
    a.approvers.signed_in(t, "Neha")
    a.approvers.signed_in(t, "neha")
    assert b.approvers.reviewers(t) == {"neha"} and b.approvers.reviewers(other) == set()
    with psycopg.connect(APP) as conn:
        conn.execute("SELECT set_config('verita.tenant_id', %s, true)", (other,))
        assert conn.execute("SELECT 1 FROM reviewers_seen WHERE tenant_id = %s", (t,)).fetchone() is None


def test_requests_for_a_target_are_all_found_and_only_for_this_tenant() -> None:
    from verita_gateway import RequestState

    t, other = tenant(), tenant()
    store = PostgresRequestStore(APP)
    for name, target in ((t, "pay_1"), (t, " PAY_1 "), (t, "pay_10"), (other, "pay_1")):
        out = refund_gateway(name).decide(refund_request(name, target))
        store.transition(name, out.decision.request_id, {out.state}, RequestState.EXECUTED)
    waiting = refund_gateway(t).decide(refund_request(t, "pay_1"))
    key = store.get(t, waiting.decision.request_id).exclusive_key or ""
    assert store.holder(other, key) is None
    held = store.holder(t, key)
    assert held is not None and held.request.request_id == waiting.decision.request_id
    states = {RequestState.EXECUTED}
    found = store.for_target(t, "refund_payment", "payment_id", "Pay_1", states)
    assert sorted(r.request.args["payment_id"] for r in found) == [" PAY_1 ", "pay_1"]
    assert store.for_target(t, "refund_payment", "payment_id", "pay_1", {RequestState.EXECUTING}) == []
    assert store.for_target(t, "other_action", "payment_id", "pay_1", states) == []


def test_webhook_events_are_claimed_once_across_servers_and_tenants() -> None:
    t, a, b = tenant(), PostgresWebhookEvents(APP), PostgresWebhookEvents(APP)
    got: list[str] = []
    threads = [threading.Thread(target=lambda: got.append(a.claim(t, "p", "e1", "h1"))) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sorted(got) == ["busy"] * 7 + ["new"]
    b.release(t, "p", "h1")
    assert b.claim(t, "p", "e1", "h1") == "new"
    b.finish(t, "p", "h1")
    assert a.claim(t, "p", "e2", "h1") == "done" and a.claim(t, "p", "e1", "h2") == "done"
    assert a.claim(t, "p", "", "h3") == "new" and a.claim(t, "p", "", "h4") == "new"  # no id: only the body counts
    assert a.claim(tenant(), "p", "e1", "h1") == "new"
    gone = PostgresWebhookEvents(APP, busy_seconds=0)
    assert gone.claim(t, "p", "", "h3") == "new"
    with psycopg.connect(APP) as conn, conn.transaction():
        conn.execute("SELECT set_config('verita.tenant_id', 'someone-else', true)")
        assert conn.execute("SELECT count(*) FROM webhook_events WHERE tenant_id = %s", (t,)).fetchone() == (0,)


def test_a_provider_reversal_with_and_without_a_later_open_request() -> None:
    class Bank:
        n = 0

        def execute(self, action: str, args: dict[str, Any], key: str) -> ExecutionResult:
            self.n += 1
            return ExecutionResult(ok=True, reference=f"ref_{self.n}")

    class Facts:
        def fresh_context(self, request: DecisionRequest) -> dict[str, Any]:
            return {"profile": {"standing": "good"}, "history": dict(NO_REFUNDS)}

    t, signer = tenant(), TokenSigner()
    gw = Gateway(registries={t: PolicyRegistry.from_directory("policies/fintech")}, store=PostgresRequestStore(APP),
                 evidence=PostgresEvidenceStore(APP), signer=signer, connectors={"refund_payment": Bank()},
                 verifier=TokenVerifier(signer.public_key, PostgresNonceStore(APP)), context_provider=Facts())

    def ask() -> Any:
        return gw.decide(DecisionRequest(tenant_id=t, action="refund_payment",
                                         args={"payment_id": "pay_1", "amount": 300}))

    def failed(ref: str, amount: float) -> Any:
        return gw.provider_reversed(t, "refund_payment", ProviderReversal(reference=ref, target="pay_1", amount=amount,
                                                                         proof="p"))
    first = ask()
    rid = first.decision.request_id
    assert gw.execute(t, rid, token=first.token, idempotency_key=rid).ok
    later = ask()
    assert later.state is RequestState.AWAITING_APPROVAL
    assert failed("ref_1", 1).state is RequestState.NEEDS_RECONCILIATION  # the target is taken, and that is fine
    assert gw.get(t, rid).exclusive_key is None
    gw.reject(t, later.decision.request_id, approver="maya", reason="no")
    second = ask()
    sid = second.decision.request_id
    token = second.token or gw.approve(t, sid, approver="maya", reason="ok")
    assert gw.execute(t, sid, token=token, idempotency_key=sid).ok
    assert failed("ref_2", 300).state is RequestState.REVERSED_BY_PROVIDER
    assert verify_chain(PostgresEvidenceStore(APP).records(t)).ok

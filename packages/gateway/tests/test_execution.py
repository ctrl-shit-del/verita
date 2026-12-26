from __future__ import annotations

import copy
import itertools
import threading
from typing import Any

import pytest
from gw_helpers import GOOD, FakeConnector, FakeContext, make_gateway

from verita_gateway import (
    DecisionRequest,
    ExecutionResult,
    GatewayError,
    InvalidTransition,
    NotSent,
    RequestState,
    Tier,
    TokenError,
    verify_chain,
)

FEE_IDS = itertools.count(1)  # one open request per fee, so each request here is about its own


def fee(amount: float = 29, tenant: str = "t1", **ctx_overrides: object) -> DecisionRequest:
    c = copy.deepcopy(GOOD)
    c["history"].update(ctx_overrides)  # type: ignore[attr-defined]
    return DecisionRequest(tenant_id=tenant, action="reverse_fee",
                           args={"amount": amount, "fee_type": "late", "fee_id": f"fee_{next(FEE_IDS)}"}, context=c)


def refund(amount: float, payment_amount: float = 2000) -> DecisionRequest:
    c = copy.deepcopy(GOOD)
    c["history"]["payment_amount"] = payment_amount  # type: ignore[index]
    return DecisionRequest(tenant_id="t1", action="refund_payment",
                           args={"payment_id": "pay_1", "amount": amount}, context=c)


def test_tier0_executes_once_and_records_evidence(gw) -> None:  # type: ignore[no-untyped-def]
    g, ev, conn = gw
    out = g.decide(fee())
    assert out.decision.tier == Tier.AUTO and out.state == RequestState.AUTHORIZED and out.token
    result = g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k1")
    assert result.ok and len(conn.calls) == 1
    assert g.get("t1", out.decision.request_id).state == RequestState.EXECUTED
    kinds = [r.kind for r in ev.records("t1")]
    assert kinds == ["decision", "execution"]
    assert verify_chain(ev.records("t1"), ev.payloads("t1")).ok


def test_regression_step_up_cannot_execute_an_escalated_request(gw) -> None:  # type: ignore[no-untyped-def]
    """Legacy bug: /step-up/{id}/confirm executed any request, including Tier 3."""
    g, _, conn = gw
    out = g.decide(fee(fee_reversals_90d=1))
    assert out.decision.tier == Tier.ESCALATE and out.token is None
    with pytest.raises(InvalidTransition):
        g.confirm_step_up("t1", out.decision.request_id, method="otp")
    assert conn.calls == []


def test_regression_double_approval_executes_once(gw) -> None:  # type: ignore[no-untyped-def]
    """Legacy bug: approving the same review case twice executed the action twice."""
    g, _, conn = gw
    out = g.decide(refund(15000, payment_amount=20000))
    assert out.decision.tier == Tier.APPROVAL
    rid = out.decision.request_id
    token = g.approve("t1", rid, approver="maya@lender", reason="verified duplicate charge")
    with pytest.raises(InvalidTransition):
        g.approve("t1", rid, approver="maya@lender", reason="again")
    assert g.execute("t1", rid, token=token, idempotency_key="k").ok
    assert g.execute("t1", rid, token=token, idempotency_key="k").ok  # same key: replayed result
    with pytest.raises(TokenError):
        g.execute("t1", rid, token=token, idempotency_key="k-other")  # token already consumed
    assert len(conn.calls) == 1


def test_concurrent_execute_runs_connector_once(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, conn = gw
    out = g.decide(fee())
    errors: list[Exception] = []

    def run(i: int) -> None:
        try:
            g.execute("t1", out.decision.request_id, token=out.token, idempotency_key=f"k{i}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(conn.calls) == 1
    assert len(errors) == 19


def test_step_up_then_execute(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, conn = gw
    out = g.decide(refund(1500))
    assert out.decision.tier == Tier.STEP_UP and out.token is None
    token = g.confirm_step_up("t1", out.decision.request_id, method="otp")
    assert g.execute("t1", out.decision.request_id, token=token, idempotency_key="k").ok
    assert len(conn.calls) == 1


def test_token_cannot_be_used_for_another_request(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, conn = gw
    a = g.decide(fee())
    b = g.decide(fee())
    with pytest.raises(TokenError, match="bound"):
        g.execute("t1", b.decision.request_id, token=a.token, idempotency_key="k")
    assert conn.calls == []


def test_token_cannot_cross_tenants(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    a = g.decide(fee(tenant="t1"))
    b = g.decide(fee(tenant="t2"))
    with pytest.raises(TokenError):
        g.execute("t2", b.decision.request_id, token=a.token, idempotency_key="k")


def test_trust_floor_raises_tier_and_explains(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    req = fee()
    req.trust_floor = Tier.STEP_UP
    req.trust_signals = ["request_burst"]
    out = g.decide(req)
    assert out.decision.tier == Tier.STEP_UP and out.decision.policy_tier == Tier.AUTO
    assert "raised to 1 by trust floor 1 (request_burst)" in out.decision.rationale


def test_class_floor_applies_to_credit_decisions(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    req = DecisionRequest(tenant_id="t1", action="change_credit_limit", args={"requested_limit": 6000},
                          context=copy.deepcopy(GOOD))
    out = g.decide(req)
    assert out.decision.tier == Tier.APPROVAL and out.decision.class_floor == Tier.APPROVAL


def test_unknown_action_escalates(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    out = g.decide(DecisionRequest(tenant_id="t1", action="wire_everything", args={}))
    assert out.decision.tier == Tier.ESCALATE and out.token is None


def test_kill_switch_escalates_new_and_blocks_authorized(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, conn = gw
    authorized = g.decide(fee())
    g.kill("t1", "reverse_fee", by="risk@lender", reason="incident")
    assert g.decide(fee()).decision.tier == Tier.ESCALATE
    result = g.execute("t1", authorized.decision.request_id, token=authorized.token, idempotency_key="k")
    assert result.error == "kill_switch" and conn.calls == []
    g.revive("t1", "reverse_fee", by="risk@lender", reason="resolved")
    assert g.decide(fee()).decision.tier == Tier.AUTO


def test_fresh_state_check_blocks_when_facts_changed() -> None:
    changed = copy.deepcopy(GOOD)
    changed["history"]["fee_reversals_90d"] = 1  # type: ignore[index]
    g, ev, conn = make_gateway(context=FakeContext(changed))
    out = g.decide(fee())
    result = g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k")
    assert not result.ok and result.error == "state_changed"
    assert g.get("t1", out.decision.request_id).state == RequestState.BLOCKED
    assert conn.calls == []
    assert ev.records("t1")[-1].kind == "blocked"


def run_failing(exc: Exception) -> tuple[ExecutionResult, RequestState, str]:
    class Fails(FakeConnector):
        def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
            raise exc

    g, ev, _ = make_gateway(connector=Fails())
    out = g.decide(fee())
    result = g.execute("t1", out.decision.request_id, token=out.token or "", idempotency_key="k")
    return result, g.get("t1", out.decision.request_id).state, ev.records("t1")[-1].kind


def test_a_failure_before_sending_is_a_plain_failure() -> None:
    result, state, kind = run_failing(NotSent("keys are not configured"))
    assert not result.ok and not result.outcome_unknown and result.error == "not_sent: keys are not configured"
    assert state is RequestState.FAILED and kind == "execution"


def test_a_crash_after_sending_needs_reconciliation() -> None:
    result, state, kind = run_failing(RuntimeError("connection reset"))
    assert result.outcome_unknown and result.error == "connector_error: RuntimeError"
    assert state is RequestState.NEEDS_RECONCILIATION and kind == "execution"


def test_approval_requires_named_approver_and_reason(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    out = g.decide(refund(15000, payment_amount=20000))
    with pytest.raises(GatewayError):
        g.approve("t1", out.decision.request_id, approver="maya", reason="  ")


def test_idempotency_key_is_required(gw) -> None:  # type: ignore[no-untyped-def]
    g, _, _ = gw
    out = g.decide(fee())
    with pytest.raises(GatewayError):
        g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="")


def test_rejected_token_is_recorded_as_evidence(gw) -> None:  # type: ignore[no-untyped-def]
    g, ev, _ = gw
    a = g.decide(fee())
    b = g.decide(fee())
    with pytest.raises(TokenError):
        g.execute("t1", b.decision.request_id, token=a.token, idempotency_key="k")
    assert ev.records("t1")[-1].kind == "token_rejected"

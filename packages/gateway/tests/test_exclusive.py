"""One open request per target: a repeat never becomes a second action."""

from __future__ import annotations

import copy
import threading
from datetime import timedelta
from typing import Any

import pytest
from gw_helpers import GOOD, FakeConnector, make_gateway

from verita_gateway import (
    DecisionOutcome,
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InvalidTransition,
    PolicyError,
    RequestState,
    Tier,
    load_policy_text,
)
from verita_gateway.mcp_proxy import GovernedToolProxy


def ask(g: Gateway, amount: float = 100, payment: str = "pay_1", tenant: str = "t1", **kw: Any) -> DecisionOutcome:
    context: dict[str, Any] = copy.deepcopy(GOOD)
    context["history"].update({"payment_amount": 50000, "refunds_30d": 0})
    return g.decide(DecisionRequest(tenant_id=tenant, action="refund_payment", context=context,
                                    args={"payment_id": payment, "amount": amount}, **kw))


def refused(g: Gateway, first: DecisionOutcome, state: RequestState, **kw: Any) -> None:
    n = len(g.list_requests("t1"))
    again = ask(g, **kw)
    assert again.repeat and again.token is None and again.state is state
    assert again.decision.request_id == first.decision.request_id and again.decision.tier is Tier.ESCALATE
    assert "earlier request for this is still open" in again.decision.rationale
    assert len(g.list_requests("t1")) == n and g.get("t1", first.decision.request_id).state is state


@pytest.mark.parametrize(("amount", "state"), [
    (100, RequestState.AUTHORIZED), (1500, RequestState.AWAITING_STEP_UP), (15000, RequestState.AWAITING_APPROVAL)])
def test_a_repeat_is_refused_while_the_first_is_open(amount: float, state: RequestState) -> None:
    g, ev, _ = make_gateway()
    first = ask(g, amount)
    refused(g, first, state)
    refused(g, first, state, amount=99)  # another amount is still the same payment
    refused(g, first, state, payment=" PAY_1 ")
    assert ev.records("t1")[-1].kind == "repeat_refused"
    assert not ask(g, payment="pay_2").repeat and not ask(g, tenant="t2").repeat


def test_a_repeat_is_refused_while_the_first_is_executing_or_unknown() -> None:
    class AsksAgain(FakeConnector):
        def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
            super().execute(action, args, idempotency_key)
            refused(g, first, RequestState.EXECUTING)
            raise TimeoutError

    conn = AsksAgain()
    g, _, _ = make_gateway(connector=conn)
    first = ask(g)
    result = g.execute("t1", first.decision.request_id, token=first.token or "", idempotency_key="k")
    assert result.error == "connector_error: TimeoutError"  # and not an assertion from the check inside
    refused(g, first, RequestState.NEEDS_RECONCILIATION)
    assert len(conn.calls) == 1


@pytest.mark.parametrize(("fail", "state"), [(True, RequestState.FAILED), (False, RequestState.EXECUTED)])
def test_a_repeat_after_the_first_closed_is_decided_normally(fail: bool, state: RequestState) -> None:
    g, _, _ = make_gateway(connector=FakeConnector(fail=fail))
    first = ask(g)
    g.execute("t1", first.decision.request_id, token=first.token or "", idempotency_key="k")
    assert g.get("t1", first.decision.request_id).state is state
    again = ask(g)
    assert not again.repeat and again.decision.request_id != first.decision.request_id
    assert bool(again.token) is fail  # once paid, a second refund needs a person


def test_rejecting_releases_and_escalated_requests_never_hold() -> None:
    g, _, _ = make_gateway()
    assert ask(g, 60000).state is RequestState.ESCALATED  # more than was paid
    first = ask(g, 15000)
    assert not first.repeat
    g.reject("t1", first.decision.request_id, approver="maya", reason="no")
    assert not ask(g, 15000).repeat


def test_concurrent_decides_give_one_token() -> None:
    g, _, _ = make_gateway()
    outs: list[DecisionOutcome] = []
    threads = [threading.Thread(target=lambda: outs.append(ask(g))) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(o.token is not None for o in outs) == 1 and len(g.list_requests("t1")) == 1


def test_a_request_id_cannot_be_reused_to_reset_a_request() -> None:
    g, _, conn = make_gateway(connector=FakeConnector(raise_exc=True))
    first = ask(g, request_id="mine")
    g.execute("t1", "mine", token=first.token or "", idempotency_key="k")
    for payment in ("pay_1", "pay_2"):
        with pytest.raises(InvalidTransition, match="already used"):
            ask(g, request_id="mine", payment=payment)
    assert g.get("t1", "mine").state is RequestState.NEEDS_RECONCILIATION and len(conn.calls) == 1


def test_an_abandoned_request_does_not_hold_forever() -> None:
    g, _, _ = make_gateway()
    first = ask(g, 1500)
    g._step_up_ttl = timedelta(0)
    second = ask(g, 1500)  # the unanswered verification is closed on the way
    assert not second.repeat and g.get("t1", first.decision.request_id).state is RequestState.BLOCKED
    with pytest.raises(InvalidTransition):
        g.confirm_step_up("t1", first.decision.request_id, method="otp")


def test_an_expired_authorization_holds_until_a_person_looks() -> None:
    """A caller that executes on its own side may have done it without reporting back."""
    g, _, _ = make_gateway(ttl=-60)
    first = ask(g)
    refused_state = ask(g)
    assert refused_state.repeat and refused_state.state is RequestState.NEEDS_RECONCILIATION
    assert refused_state.decision.request_id == first.decision.request_id


def test_exclusive_args_must_be_required() -> None:
    with pytest.raises((PolicyError, ValueError), match="exclusive_on"):
        load_policy_text("id: x\nversion: '1'\naction: {name: a, risk_class: money_movement, required_args: [b], "
                         "amount_arg: b, "
                         "exclusive_on: [c]}\ndefault_tier: 3\nclauses: []\n")


def test_mcp_proxy_reports_a_repeat() -> None:
    import asyncio

    class Never:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            raise AssertionError

    g, _, _ = make_gateway()
    ask(g)
    context: dict[str, Any] = copy.deepcopy(GOOD)
    context["history"].update({"payment_amount": 50000, "refunds_30d": 0})
    res = asyncio.run(GovernedToolProxy(g, "t1", Never()).call(
        "refund_payment", {"payment_id": "pay_1", "amount": 100}, context=context))
    assert res.status == "already_open"


def test_an_ask_that_escalates_points_to_the_same_persons_open_request() -> None:
    g, _, _ = make_gateway()
    first = ask(g, 1500, subject="asha")
    refused(g, first, RequestState.AWAITING_STEP_UP, amount=60000, subject="asha")  # more than was paid
    other = ask(g, 60000, subject="vikram")  # must not learn about someone else's request
    assert not other.repeat and other.state is RequestState.ESCALATED
    assert other.decision.request_id != first.decision.request_id
    g.reject("t1", first.decision.request_id, approver="maya", reason="no")
    assert not ask(g, 60000, subject="asha").repeat

"""The chat assistant can't ask for money actions, unless two people allow it; and then the usual tiers decide."""

from __future__ import annotations

from typing import Any

import pytest
from gw_helpers import GOOD, POLICIES, make_gateway

from verita_gateway import (
    ApproverError,
    AssistantRefused,
    DecisionRequest,
    Gateway,
    PolicyRegistry,
    RequestState,
    Tier,
)

FEE = {"amount": 29, "fee_type": "late", "fee_id": "fee_1"}


def ask(action: str = "reverse_fee", args: dict[str, Any] | None = None, **kw: Any) -> DecisionRequest:
    return DecisionRequest(tenant_id="t1", action=action, args=FEE if args is None else args, context=GOOD, **kw)


def allow(g: Gateway, on: bool = True) -> None:
    p = g.approvers.propose_assistant_money("t1", on, proposer="ravi", note="our assistant handles these")
    g.approvers.publish("t1", p.id, approver="neha", reason="agreed")


def payloads(ev: Any, kind: str) -> list[dict[str, Any]]:
    return [ev.payloads("t1")[r.seq] for r in ev.records("t1") if r.kind == kind]


def all_policies() -> PolicyRegistry:
    reg = PolicyRegistry()
    for folder in ("cards", "core", "disputes", "fintech"):
        extra = PolicyRegistry.from_directory(POLICIES / folder)
        for a in extra.actions():
            if (p := extra.get(a.name)) is not None:
                reg.add(p)
    return reg


def test_every_action_that_handles_money_is_refused_and_leaves_no_request() -> None:
    g, ev, conn = make_gateway()
    g._base["t1"] = reg = all_policies()
    money = {a.name for a in reg.actions() if reg.get(a.name).needs_amount}  # type: ignore[union-attr]
    assert {"refund_payment", "reverse_payment", "pay_compensation", "reverse_fee", "change_credit_limit"} <= money
    for a in reg.actions():
        assert g.assistant_may("t1", a.name) is (a.name not in money)
    for name in [*sorted(money), "no_such_action"]:
        with pytest.raises(AssistantRefused):
            g.decide(ask(name, {}), by_assistant=True)
    assert g.list_requests("t1") == [] and conn.calls == [] and payloads(ev, "decision") == []
    assert [p["action"] for p in payloads(ev, "assistant_refused")] == [*sorted(money), "no_such_action"]


def test_other_actions_still_go_through() -> None:
    g, ev, _ = make_gateway()
    out = g.decide(ask("issue_replacement_card", {"reason": "lost"}), by_assistant=True)
    assert out.state is not RequestState.ESCALATED
    body = payloads(ev, "decision")[0]
    assert body["by_assistant"] is True and body["assistant_money_allowed"] is False


def test_allowing_it_takes_two_people_and_every_decision_is_flagged() -> None:
    g, ev, _ = make_gateway()
    p = g.approvers.propose_assistant_money("t1", True, proposer="ravi", note="x")
    with pytest.raises(AssistantRefused):  # proposing changes nothing
        g.decide(ask(), by_assistant=True)
    with pytest.raises(ApproverError, match="you proposed"):
        g.approvers.publish("t1", p.id, approver="Ravi", reason="ok")
    now = g.approvers.publish("t1", p.id, approver="neha", reason="ok")
    assert now.assistant_money and not now.trust_caller_facts  # the other switch is its own
    kinds = [r.kind for r in ev.records("t1") if r.kind.startswith("assistant_money")]
    assert kinds == [f"assistant_money_{k}" for k in ("proposed", "refused", "published")]
    first = g.decide(ask(), by_assistant=True)
    assert first.token and g.get("t1", first.decision.request_id).by_assistant
    assert payloads(ev, "decision")[0]["assistant_money_allowed"] is True
    assert g.decide(ask(), by_assistant=True).repeat and payloads(ev, "repeat_refused")[0]["assistant_money_allowed"]
    g.decide(ask(args={**FEE, "fee_id": "fee_2"}))  # someone else asking isn't flagged
    assert payloads(ev, "decision")[1]["assistant_money_allowed"] is False
    with pytest.raises(AssistantRefused):  # another tenant's setting is its own
        g.decide(ask().model_copy(update={"tenant_id": "t2"}), by_assistant=True)


@pytest.mark.parametrize("amount", [1, 29, 60, 75, 99, 100, 101, 5000])
@pytest.mark.parametrize("floor", list(Tier))
def test_being_allowed_never_changes_the_tier(amount: float, floor: Tier) -> None:
    decided = []
    for by_assistant in (False, True):
        g, _, _ = make_gateway()
        allow(g)
        out = g.decide(ask(args={**FEE, "amount": amount}, trust_floor=floor), by_assistant=by_assistant)
        decided.append((out.decision.tier, out.decision.matched_clause, out.state, out.token is not None))
    assert decided[0] == decided[1] and decided[1][0] >= floor


def test_turning_it_off_stops_what_is_still_waiting() -> None:
    g, _, conn = make_gateway()
    allow(g)
    out = g.decide(ask(trust_floor=Tier.APPROVAL), by_assistant=True)
    token = g.approve("t1", out.decision.request_id, approver="maya", reason="ok")
    allow(g, False)
    result = g.execute("t1", out.decision.request_id, token=token, idempotency_key="k")
    assert result.error == "assistant_money_off" and conn.calls == []
    assert g.get("t1", out.decision.request_id).state is RequestState.BLOCKED


def test_unreadable_settings_mean_no() -> None:
    g, _, _ = make_gateway()
    allow(g)

    def broken(_: str) -> Any:
        raise RuntimeError("database down")

    g._governance.approvers = broken  # type: ignore[method-assign]
    with pytest.raises(AssistantRefused):
        g.decide(ask(), by_assistant=True)

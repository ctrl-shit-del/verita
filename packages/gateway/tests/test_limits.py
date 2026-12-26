"""Approval limits, checked in one place whichever route the approval comes from."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from gw_helpers import GOOD, make_gateway

from verita_gateway import (
    ApprovalRefused,
    DecisionRequest,
    Gateway,
    GatewayError,
    PublishedPolicy,
    RequestState,
    load_policy_text,
)
from verita_gateway.models import RiskClass

LIMITS = {"Maya@acme": 20000.0}


def waiting(g: Gateway, amount: float, **kw: Any) -> str:
    context: dict[str, Any] = copy.deepcopy(GOOD)
    context["history"].update({"payment_amount": 50000, "refunds_30d": 0})
    out = g.decide(DecisionRequest(tenant_id="t1", action="refund_payment", context=context,
                                   args={"payment_id": f"pay_{amount}", "amount": amount}, **kw))
    assert out.state is RequestState.AWAITING_APPROVAL
    return out.decision.request_id


@pytest.mark.parametrize("who", ["maya@acme", " MAYA@Acme "])
def test_above_the_limit_is_refused_and_in_evidence(who: str) -> None:
    g, ev, _ = make_gateway(limits=LIMITS)
    rid = waiting(g, 40000)
    with pytest.raises(ApprovalRefused, match="Above your approval limit of 20,000"):
        g.approve("t1", rid, approver=who, reason="fine")
    last = ev.records("t1")[-1]
    said = ev.payloads("t1")[last.seq]
    assert last.kind == "approval_refused" and last.request_id == rid
    assert said["approver"] == who and said["amount"] == 40000 and said["limit"] == 20000
    assert g.get("t1", rid).state is RequestState.AWAITING_APPROVAL
    assert g.approve("t1", rid, approver="neha@acme", reason="checked")


def test_up_to_the_limit_is_allowed() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    assert g.approve("t1", waiting(g, 20000), approver="maya@acme", reason="ok")


def test_an_old_published_policy_keeps_working_but_not_for_limited_approvers() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    current = g.policy("t1", "refund_payment")
    assert current is not None
    text = current.source.replace("  amount_arg: amount\n", "").replace('version: "1.1"', 'version: "1.0-old"')
    old = load_policy_text(text, published=True)
    g._governance.publish("t1", PublishedPolicy("refund_payment", old.policy.version, old.policy.content_hash, text,
                                                "neha"))
    assert g.policy("t1", "reverse_fee") is not None  # the tenant's other actions are unaffected
    rid = waiting(g, 15000)
    with pytest.raises(ApprovalRefused, match="can't be read"):
        g.approve("t1", rid, approver="maya@acme", reason="ok")
    assert g.approve("t1", rid, approver="neha@acme", reason="ok")


def test_unreadable_policies_refuse_limited_approvers() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    rid = waiting(g, 15000)

    class Broken:
        def state(self, tenant_id: str) -> None:
            raise ConnectionError

    g._governance = Broken()  # type: ignore[assignment]
    with pytest.raises(ApprovalRefused, match="can't be read"):
        g.approve("t1", rid, approver="maya@acme", reason="ok")


def test_the_requester_is_the_same_person_in_any_case() -> None:
    g, _, _ = make_gateway()
    rid = waiting(g, 15000, requested_by="ravi@acme")
    with pytest.raises(GatewayError, match="someone else"):
        g.approve("t1", rid, approver="Ravi@Acme", reason="ok")


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")])
def test_nonsense_limits_are_rejected_at_startup(bad: float) -> None:
    with pytest.raises(ValueError, match="approval limits"):
        make_gateway(limits={"maya": bad})


def test_credit_decisions_have_a_limit_too() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    compiled = g.policy("t1", "change_credit_limit")
    assert compiled is not None and compiled.action.risk_class is RiskClass.CREDIT_DECISION
    assert compiled.action.rupees({"requested_limit": 25000}) == 25000

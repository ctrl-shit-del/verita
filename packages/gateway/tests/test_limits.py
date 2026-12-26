"""Approval limits, checked in one place whichever route the approval comes from."""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml
from gw_helpers import GOOD, make_gateway

from verita_gateway import (
    ApprovalRefused,
    ApproverError,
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
    assert said["approver"] == who and said["amount"] == 40000
    assert g.get("t1", rid).state is RequestState.AWAITING_APPROVAL
    assert g.approve("t1", rid, approver="neha@acme", reason="checked")


def test_up_to_the_limit_is_allowed() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    assert g.approve("t1", waiting(g, 20000), approver="maya@acme", reason="ok")


def test_an_old_published_policy_keeps_working_but_not_for_limited_approvers() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    current = g.policy("t1", "refund_payment")
    assert current is not None
    doc = yaml.safe_load(current.source)
    doc["version"] = "1.0-old"
    for later in ("amount_arg", "cumulative"):  # neither existed yet
        del doc["action"][later]
    doc["clauses"] = [c for c in doc["clauses"] if c["id"] not in {"RF-7", "RF-8"}]
    text = yaml.safe_dump(doc)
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


# ---- changing a limit takes two people -------------------------------------------------------
def test_a_published_limit_applies_at_once_and_is_in_evidence() -> None:
    g, ev, _ = make_gateway(limits=LIMITS)
    rid, book = waiting(g, 40000), g.approvers
    p = book.propose_limit("t1", "MAYA@acme", 50000, proposer="ravi@acme", note="covers for the lead")
    with pytest.raises(ApprovalRefused):  # proposing changes nothing
        g.approve("t1", rid, approver="maya@acme", reason="ok")
    book.publish("t1", p.id, approver="neha@acme", reason="agreed")
    assert g.approve("t1", rid, approver="maya@acme", reason="ok")
    assert book.settings("t2").limits == {"maya@acme": 20000}  # another tenant's limits are its own
    kinds = [r.kind for r in ev.records("t1")]
    assert [k for k in kinds if k.startswith("limit")] == ["limits_seeded", "limit_proposed", "limit_published"]
    said = next(ev.payloads("t1")[r.seq] for r in ev.records("t1") if r.kind == "limit_published")
    assert (said["from"], said["to"], said["proposer"], said["approver"], said["version"]) == (
        20000, 50000, "ravi@acme", "neha@acme", 2)


@pytest.mark.parametrize("limit", [50000, None])
def test_nobody_publishes_a_raise_of_their_own_limit(limit: float | None) -> None:
    g, ev, _ = make_gateway(limits=LIMITS)
    p = g.approvers.propose_limit("t1", "maya@acme", limit, proposer="ravi@acme", note="x")
    with pytest.raises(ApproverError, match="raises your own limit"):
        g.approvers.publish("t1", p.id, approver=" Maya@Acme", reason="ok")
    with pytest.raises(ApproverError, match="you proposed"):
        g.approvers.publish("t1", p.id, approver="RAVI@acme", reason="ok")
    assert [r.kind for r in ev.records("t1")][-2:] == ["limit_refused"] * 2
    assert g.approvers.settings("t1").limits == {"maya@acme": 20000}


def test_a_person_may_publish_a_cut_to_their_own_limit() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    p = g.approvers.propose_limit("t1", "maya@acme", 100, proposer="ravi@acme", note="x")
    assert g.approvers.publish("t1", p.id, approver="maya@acme", reason="fine").limits == {"maya@acme": 100}
    first = g.approvers.propose_limit("t1", "neha@acme", 900, proposer="ravi@acme", note="had none")
    assert not first.raises


def test_a_stale_or_closed_proposal_cannot_be_published() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    book = g.approvers
    old = book.propose_limit("t1", "maya@acme", 30000, proposer="ravi@acme", note="x")
    cut = book.propose_limit("t1", "maya@acme", 10, proposer="ravi@acme", note="incident")
    other = book.propose_limit("t1", "ravi@acme", 5, proposer="neha@acme", note="x")
    book.publish("t1", cut.id, approver="neha@acme", reason="ok")
    with pytest.raises(ApproverError, match="changed since"):
        book.publish("t1", old.id, approver="neha@acme", reason="ok")
    book.publish("t1", other.id, approver="zoe@acme", reason="ok")  # a different person's change is unaffected
    with pytest.raises(ApproverError, match="already published"):
        book.publish("t1", cut.id, approver="neha@acme", reason="ok")
    book.withdraw("t1", old.id, by="ravi@acme", reason="outdated")
    with pytest.raises(ApproverError, match="already withdrawn"):
        book.publish("t1", old.id, approver="neha@acme", reason="ok")
    assert book.settings("t1").limits == {"maya@acme": 10, "ravi@acme": 5}


@pytest.mark.parametrize(("who", "limit", "note"), [
    ("", 5, "x"), ("maya", -1, "x"), ("maya", float("nan"), "x"), ("maya", 5, " "), ("maya@acme", 20000, "same")])
def test_bad_proposals_are_rejected(who: str, limit: float, note: str) -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    with pytest.raises(ApproverError):
        g.approvers.propose_limit("t1", who, limit, proposer="ravi@acme", note=note)


def test_when_limits_cannot_be_read_nobody_approves() -> None:
    g, _, _ = make_gateway(limits=LIMITS)
    rid = waiting(g, 15000)

    def down(tenant_id: str) -> None:
        raise ConnectionError

    g._governance.approvers = down  # type: ignore[method-assign,assignment]
    with pytest.raises(ApprovalRefused, match="nobody can decide"):
        g.approve("t1", rid, approver="neha@acme", reason="ok")
    assert g.needs_second_reviewer("t1", rid)


def test_configuration_only_sets_the_first_limits() -> None:
    g, ev, _ = make_gateway(limits=LIMITS)
    g.approvers.settings("t1")
    g.approvers.seed("t1", {"maya@acme": 10**9})  # a restart with other configuration
    assert g.approvers.settings("t1").limits == {"maya@acme": 20000}
    assert [r.kind for r in ev.records("t1")] == ["limits_seeded"]

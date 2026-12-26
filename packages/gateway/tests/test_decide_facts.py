"""Facts come from the context provider when a request is decided, not from whoever is asking."""

from __future__ import annotations

import copy
from typing import Any

import pytest
import yaml
from gw_helpers import GOOD, POLICIES, make_gateway

from verita_gateway import ApproverError, DecisionRequest, Gateway, GatewayError, RequestState, Tier, load_policy_text
from verita_gateway.replay import cases_from_evidence


class Provider:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)  # the last one repeats

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer)


def facts(**history: Any) -> dict[str, Any]:
    c: dict[str, Any] = copy.deepcopy(GOOD)
    c["history"].update(history)
    return c


def ask(context: dict[str, Any]) -> DecisionRequest:
    return DecisionRequest(tenant_id="t1", action="reverse_fee", args={"amount": 29, "fee_type": "late", "fee_id": "fee_1"},
                           context=context)


def decision_payload(ev: Any) -> dict[str, Any]:
    return next(ev.payloads("t1")[r.seq] for r in ev.records("t1") if r.kind == "decision")


def test_forged_facts_are_ignored_and_flagged() -> None:
    real, forged = facts(fee_reversals_90d=3), facts(fee_reversals_90d=0)
    g, ev, _ = make_gateway(context=Provider(real))  # type: ignore[arg-type]
    out = g.decide(ask(forged))
    assert out.decision.tier > Tier.AUTO and out.token is None
    body = decision_payload(ev)
    real["history"].update(reversed_so_far=0, reversible_remaining=100)  # worked out by the gateway
    assert body["context"] == real and body["context_derived"] == real and body["context_supplied"] == forged
    assert body["context_disagrees"] is True
    assert g.get("t1", out.decision.request_id).request.context == real  # what an approver is shown
    (case,), _ = cases_from_evidence(ev.records("t1"), ev.payloads("t1"), "reverse_fee")
    assert case.context == real  # replays use the facts it was decided on


def test_agreeing_or_silent_callers_are_not_flagged() -> None:
    for supplied in (facts(), {}, {"history": {}}):
        g, ev, _ = make_gateway(context=Provider(facts()))  # type: ignore[arg-type]
        assert g.decide(ask(supplied)).decision.tier == Tier.AUTO
        assert decision_payload(ev)["context_disagrees"] is False


def test_a_forged_key_inside_a_provided_section_is_dropped() -> None:
    g, ev, _ = make_gateway(context=Provider(facts()))  # type: ignore[arg-type]
    g.decide(ask(facts(invented=True)))
    body = decision_payload(ev)
    assert "invented" not in body["context"]["history"] and body["context_disagrees"] is True


def card(context: dict[str, Any]) -> DecisionRequest:
    return DecisionRequest(tenant_id="t1", action="issue_replacement_card", args={"reason": "lost"}, context=context)


def trust(g: Gateway, on: bool = True) -> None:
    p = g.approvers.propose_trust_caller_facts("t1", on, proposer="ravi", note="our own backend calls this")
    g.approvers.publish("t1", p.id, approver="neha", reason="agreed")


@pytest.mark.parametrize("answer", [None, {"history": facts()["history"]}])
def test_without_money_the_callers_facts_still_fill_the_gaps(answer: Any) -> None:
    g, ev, _ = make_gateway(context=Provider(answer))  # type: ignore[arg-type]
    out = g.decide(card(facts()))
    assert not out.decision.evaluation_errors and decision_payload(ev)["context"] == facts()
    g.confirm_step_up("t1", out.decision.request_id, method="sms")
    kept = {} if answer is None else {k: v for k, v in facts().items() if k != "history"}
    assert g.get("t1", out.decision.request_id).caller_facts == kept


def test_for_money_a_section_the_provider_does_not_know_is_not_the_callers() -> None:
    g, ev, _ = make_gateway(context=Provider({"history": facts()["history"]}))  # type: ignore[arg-type]
    out = g.decide(ask(facts()))
    assert out.state is RequestState.ESCALATED and "profile" not in decision_payload(ev)["context"]
    assert decision_payload(ev)["caller_facts_ignored"] == ["profile"]


def test_a_tenant_that_trusts_callers_gets_the_section_and_the_flag() -> None:
    g, ev, conn = make_gateway(context=Provider({"history": facts()["history"]}))  # type: ignore[arg-type]
    trust(g)
    out = g.decide(ask(facts()))
    assert out.decision.tier == Tier.AUTO and out.token
    rec = g.get("t1", out.decision.request_id)
    assert rec.caller_facts == {"profile": facts()["profile"]} and rec.caller_facts_trusted
    assert decision_payload(ev)["caller_facts_trusted"] is True
    assert g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k").ok and len(conn.calls) == 1


@pytest.mark.parametrize(("known", "filled"), [
    ({"history": facts(fee_reversals_90d=3)["history"]}, ["profile"]),
    ({"history": {"fee_amount": 100}}, ["profile"]),  # a gap inside a section isn't filled either
    ({"history": {}}, ["profile"]),
    ({**facts(fee_reversals_90d=3), "profile": {"standing": "blocked"}}, []),
    ({}, ["history", "profile"])])
def test_a_trusted_caller_only_fills_missing_sections_and_each_is_flagged(known: Any, filled: list[str]) -> None:
    g, ev, _ = make_gateway(context=Provider(known))  # type: ignore[arg-type]
    trust(g)
    said = facts(fee_reversals_90d=0, invented=True)
    out = g.decide(ask(said))
    body = decision_payload(ev)
    worked_out = {"reversed_so_far", "reversible_remaining"}  # by the gateway
    for section in ("history", "profile"):
        used = {k: v for k, v in body["context"][section].items() if k not in worked_out}
        assert used == (said if section in filled else known)[section]
    assert body["caller_facts_used"] == filled and body["caller_facts_ignored"] == []
    assert body["caller_facts_trusted"] is bool(filled)
    assert body["context_disagrees"] is bool(known)  # the overruled claims are flagged too
    assert (out.token is None) is bool(known)


def test_trusting_callers_never_fills_in_for_a_provider_that_has_nothing_or_fails() -> None:
    for answer in (None, RuntimeError("x")):
        g, _, _ = make_gateway(context=Provider(answer))  # type: ignore[arg-type]
        trust(g)
        assert g.decide(ask(facts())).state is RequestState.ESCALATED


# ---- no provider at all ----------------------------------------------------------------------------
def bare() -> tuple[Gateway, Any, Any]:
    g, ev, conn = make_gateway()
    g._context = None
    return g, ev, conn


@pytest.mark.parametrize(("action", "args"), [
    ("reverse_fee", {"amount": 29, "fee_type": "late", "fee_id": "fee_1"}),
    ("refund_payment", {"payment_id": "pay_1", "amount": 100}),
    ("change_credit_limit", {"requested_limit": 5000})])  # not a money class, but it declares amount_arg
def test_without_a_provider_money_escalates(action: str, args: dict[str, Any]) -> None:
    g, ev, _ = bare()
    out = g.decide(DecisionRequest(tenant_id="t1", action=action, args=args, context=facts()))
    assert out.state is RequestState.ESCALATED and out.token is None
    assert "Nothing verified the facts" in out.decision.rationale
    assert decision_payload(ev)["caller_facts_ignored"] == ["history", "profile"]
    with pytest.raises(GatewayError):
        g.approve("t1", out.decision.request_id, approver="maya", reason="ok")


def test_trust_is_governed_flagged_and_checked_again_before_the_money_moves() -> None:
    g, ev, conn = bare()
    p = g.approvers.propose_trust_caller_facts("t1", True, proposer="ravi", note="x")
    assert g.decide(ask(facts())).state is RequestState.ESCALATED  # proposing changes nothing
    with pytest.raises(ApproverError, match="you proposed"):
        g.approvers.publish("t1", p.id, approver="Ravi", reason="ok")
    assert g.approvers.publish("t1", p.id, approver="neha", reason="ok").trust_caller_facts
    with pytest.raises(ApproverError, match="already the case"):
        g.approvers.propose_trust_caller_facts("t1", True, proposer="ravi", note="x")
    kinds = [r.kind for r in ev.records("t1") if r.kind.startswith("trust")]
    assert kinds == [f"trust_caller_facts_{k}" for k in ("proposed", "refused", "published")]
    out = g.decide(ask(facts()))
    assert out.token and ev.payloads("t1")[ev.records("t1")[-1].seq]["caller_facts_trusted"] is True
    assert g.decide(DecisionRequest(tenant_id="t2", action="reverse_fee", args=ask({}).args,
                                    context=facts())).token is None  # another tenant's setting is its own
    trust(g, False)
    result = g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k")
    assert result.error == "fresh check unavailable" and conn.calls == []


def test_an_unreadable_setting_means_no_trust() -> None:
    g, _, _ = bare()
    trust(g)

    def down(tenant_id: str) -> None:
        raise ConnectionError

    g._governance.approvers = down  # type: ignore[method-assign,assignment]
    assert g.decide(ask(facts())).state is RequestState.ESCALATED


def test_trusted_callers_cannot_talk_down_what_verita_already_paid() -> None:
    g, _, conn = bare()
    trust(g)

    def refund(amount: float) -> Any:
        return g.decide(DecisionRequest(tenant_id="t1", action="refund_payment", context=facts(
            payment_amount=400, refunded_so_far=0, refundable_remaining=400),
            args={"payment_id": "pay_1", "amount": amount}))

    first = refund(300)
    assert g.execute("t1", first.decision.request_id, token=first.token, idempotency_key="k").ok
    assert refund(200).decision.matched_clause == "RF-7" and len(conn.calls) == 1


def test_a_new_policy_version_cannot_quietly_stop_adding_up() -> None:
    g, _, _ = make_gateway()
    text = (POLICIES / "fintech" / "refund_payment.yaml").read_text()
    doc = yaml.safe_load(text)
    del doc["action"]["cumulative"]
    doc["version"] = "9"
    with pytest.raises(GatewayError, match="adds up earlier amounts"):
        g.publish_policy("t1", load_policy_text(yaml.safe_dump(doc)), proposer="a", approver="b", reason="r",
                         replay_summary="s")


def test_a_section_the_provider_stops_returning_is_not_taken_from_the_caller() -> None:
    whole = facts()
    g, _, conn = make_gateway(context=Provider(whole, {"profile": whole["profile"]}))  # type: ignore[arg-type]
    out = g.decide(ask(facts()))
    assert out.token
    result = g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k")
    assert result.error == "state_changed" and conn.calls == []


def test_facts_changing_after_the_decision_still_block() -> None:
    g, _, conn = make_gateway(context=Provider(facts(), facts(fee_reversals_90d=3)))  # type: ignore[arg-type]
    out = g.decide(ask(facts()))
    assert out.token
    result = g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k")
    assert result.error == "state_changed" and conn.calls == []


def test_unreadable_facts_escalate_and_cannot_be_approved() -> None:
    g, ev, _ = make_gateway(context=Provider(RuntimeError("db password is hunter2")))  # type: ignore[arg-type]
    out = g.decide(ask(facts()))
    assert out.state is RequestState.ESCALATED and out.token is None
    assert out.decision.evaluation_errors == ["context: RuntimeError"] and "hunter2" not in str(decision_payload(ev))
    with pytest.raises(GatewayError):
        g.approve("t1", out.decision.request_id, approver="maya", reason="ok")

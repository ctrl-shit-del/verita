"""Facts come from the context provider when a request is decided, not from whoever is asking."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from gw_helpers import GOOD, make_gateway

from verita_gateway import DecisionRequest, GatewayError, RequestState, Tier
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


def test_sections_the_provider_does_not_know_stay_the_callers_through_execution() -> None:
    history = {"history": facts()["history"]}
    g, _, conn = make_gateway(context=Provider(history))  # type: ignore[arg-type]
    out = g.decide(ask(facts()))
    assert out.decision.tier == Tier.AUTO and out.token
    assert g.get("t1", out.decision.request_id).caller_facts == {"profile": facts()["profile"]}
    assert g.execute("t1", out.decision.request_id, token=out.token, idempotency_key="k").ok and len(conn.calls) == 1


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

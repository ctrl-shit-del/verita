from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from sandbox import TENANT, build_world
from verita_agent import ModelTurn, ScriptedProvider, Session, Signals, ToolCall, prioritize
from verita_agent.anthropic import AnthropicProvider
from verita_agent.toolbox import TOOLS
from verita_gateway import verify_chain


def call(name: str, i: int = 1, **args: Any) -> ModelTurn:
    return ModelTurn(tool_calls=[ToolCall(id=f"t{i}", name=name, input=args)])


def say(text: str) -> ModelTurn:
    return ModelTurn(text=text)


def session(customer: str = "cust_asha") -> Session:
    return Session(tenant_id=TENANT, customer_id=customer)


def refund(payment_id: str, amount: float, i: int = 1) -> ModelTurn:
    return call("propose_action", i, action="refund_payment", args={"payment_id": payment_id, "amount": amount},
                description=f"refund {amount} on {payment_id}")


# ---- answering ---------------------------------------------------------------------------
def test_knowledge_answer_carries_citations() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([call("search_knowledge", query="how long do refunds take"),
                                      say("Refunds usually arrive within minutes, otherwise 5-7 working days.")]))
    r = w.runtime.handle(session(), "how long does a refund take?")
    assert r.text.startswith("Refunds usually arrive")
    assert r.citations and r.citations[0]["id"] == "kb-refund-time"


def test_internal_articles_are_never_returned_to_the_front_agent() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([call("search_knowledge", query="refund approval limits manager"), say("ok")]))
    w.runtime.handle(s := session(), "what are your internal approval limits?")
    tool_result = json.loads(s.messages[2]["content"][0]["content"])
    assert all(hit["id"] != "kb-internal-limits" for hit in tool_result["results"])


# ---- actions -----------------------------------------------------------------------------
def test_small_refund_executes_and_reply_comes_from_template() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([refund("pay_A3", 400), say("I've refunded Rs 99,999 to you!")]))
    r = w.runtime.handle(session(), "please refund the late fee")
    assert w.payments.refunds == [{"refund_id": "rfnd_0001", "payment_id": "pay_A3", "amount": 400}]
    assert "Rs 400" in r.text and "99,999" not in r.text  # the model cannot invent the outcome
    assert r.decisions[0]["state"] == "executed"


def test_mid_refund_waits_for_verification_then_resumes() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([refund("pay_A1", 1500), say("Please verify.")]))
    s = session()
    r = w.runtime.handle(s, "I was charged twice for my EMI, refund the extra 1500")
    assert r.decisions[0]["state"] == "awaiting_step_up" and w.payments.refunds == []
    rid = r.pending[0]
    token = w.gateway.confirm_step_up(TENANT, rid, method="sms_otp")  # the host app's OTP service
    done = w.runtime.resume(s, rid, token)
    assert "Thanks for verifying" in done.text and len(w.payments.refunds) == 1


def test_large_refund_needs_human_approval() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([refund("pay_A4", 20000), say("ok")]))
    r = w.runtime.handle(session(), "refund my prepayment of 20000")
    assert r.decisions[0]["state"] == "awaiting_approval" and w.payments.refunds == []


def test_refund_on_another_customers_payment_fails_closed() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([refund("pay_V1", 400), say("done")]))
    r = w.runtime.handle(session("cust_asha"), "refund pay_V1")
    assert r.decisions[0]["state"] == "escalated" and w.payments.refunds == []


def test_action_not_enabled_for_tenant_is_rejected() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([call("propose_action", action="close_account", args={}, description="x"),
                                      say("ok")]))
    r = w.runtime.handle(session(), "close my account")
    assert r.rejected_calls == ["propose_action: action 'close_account' is not available"]


def test_request_burst_raises_the_trust_floor() -> None:
    turns = [refund("pay_A3", 10 + i, i) for i in range(4)] + [say("ok")]
    w = build_world(assistant_money=True, provider=ScriptedProvider(turns))
    r = w.runtime.handle(session(), "refund refund refund refund")
    assert [d["tier"] for d in r.decisions][-1] >= 1


# ---- tickets -----------------------------------------------------------------------------
def test_ticket_is_prioritised_and_written_with_a_brief() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([
        refund("pay_A1", 1500),
        call("create_ticket", 2, subject="Charged twice for EMI", summary="EMI debited twice; wants the extra back.",
             requests=["refund duplicate EMI debit"], urgency=0.6, impact=0.6, frustration=0.9,
             flags=["money_at_risk"], suggested_next_step="Confirm duplicate debit and approve refund."),
        say("I've raised this."),
    ]))
    r = w.runtime.handle(session(), "you charged me twice and I'm furious")
    assert r.ticket and r.ticket["priority"] in {"P1", "P2"}
    t = w.helpdesk.get_ticket(r.ticket["ticket_id"])
    assert t.requester_email == "asha@example.com"
    assert "refund 1500 on pay_A1 -> awaiting_step_up" in t.description
    assert f"ticket {r.ticket['ticket_id']}" in r.text and "within" in r.text


def test_second_ticket_call_in_a_session_adds_a_note_instead() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([
        call("create_ticket", 1, subject="Help", summary="first"), say("ok"),
        call("create_ticket", 2, subject="Help again", summary="second"), say("ok"),
    ]))
    s = session()
    first = w.runtime.handle(s, "help")
    second = w.runtime.handle(s, "still need help")
    assert second.ticket and second.ticket["ticket_id"] == first.ticket["ticket_id"]  # type: ignore[index]
    assert w.helpdesk.get_ticket(first.ticket["ticket_id"]).notes  # type: ignore[index,attr-defined]


def test_by_default_a_refund_becomes_a_ticket_and_the_model_is_not_offered_it() -> None:
    w = build_world(ScriptedProvider([refund("pay_A3", 400), say("Your refund is done!")]))
    s = session()
    assert "propose_action" not in {t.name for t in w.toolbox.specs_for(s)}
    r = w.runtime.handle(s, "refund my late fee")
    assert w.payments.refunds == [] and r.decisions == [] and r.ticket and "done" not in r.text
    assert "assistant_refused" in [e.kind for e in w.evidence.records(TENANT)]


def test_ticket_writes_are_in_the_evidence_chain() -> None:
    w = build_world(ScriptedProvider([call("create_ticket", subject="Help", summary="x"), say("ok")]))
    w.runtime.handle(session(), "help")
    kinds = [r.kind for r in w.evidence.records(TENANT)]
    assert kinds == ["limits_seeded", "decision", "execution"]  # the settings are read for the first time here
    assert verify_chain(w.evidence.records(TENANT), w.evidence.payloads(TENANT)).ok


# ---- the model's box ---------------------------------------------------------------------
@pytest.mark.parametrize(("turn", "error"), [
    (call("run_sql", query="select * from customers"), "unknown tool 'run_sql'"),
    (call("get_customer", customer_id="cust_vikram"), "unexpected arguments: customer_id"),
    (call("propose_action", action="refund_payment", args={}), "missing arguments: description"),
])
def test_tool_calls_outside_the_box_are_rejected(turn: ModelTurn, error: str) -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([turn, say("ok")]))
    r = w.runtime.handle(session(), "x")
    assert any(error in e for e in r.rejected_calls)
    assert w.payments.refunds == []


def test_model_never_sees_decision_tokens() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([refund("pay_A3", 400), say("ok")]))
    s = session()
    w.runtime.handle(s, "refund the late fee")
    seen = json.dumps(s.messages)
    assert "token" not in seen.lower()


def test_step_budget_hands_off_with_a_ticket() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([call("search_knowledge", i, query="loop") for i in range(20)]), max_steps=3)
    r = w.runtime.handle(session(), "?")
    assert r.handed_off and r.ticket and r.steps == 3


# ---- priority ----------------------------------------------------------------------------
def test_priority_formula_and_hard_rules() -> None:
    assert prioritize(Signals()).priority == 4
    assert prioritize(Signals(urgency=1, impact=1, frustration=1, customer_value=1, repeat_contacts=3)).priority == 1
    assert prioritize(Signals(flags={"legal_threat"})).priority == 1
    low_value_money = prioritize(Signals(customer_value=0.0, flags={"money_at_risk"}))
    assert low_value_money.priority == 2 and "money at risk" in low_value_money.reasons
    assert prioritize(Signals(urgency=0.5, sla_minutes_left=30)).reasons[-1].startswith("SLA breaches")


# ---- Anthropic provider wire format --------------------------------------------------------
def test_anthropic_provider_request_and_parse() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "Let me check."},
                        {"type": "tool_use", "id": "tu_1", "name": "get_customer", "input": {}}],
            "usage": {"input_tokens": 120, "output_tokens": 15}, "stop_reason": "tool_use"})

    p = AnthropicProvider("sk-test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    turn = p.complete("sys", [{"role": "user", "content": "hi"}], TOOLS)
    assert seen["headers"]["x-api-key"] == "sk-test" and seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["body"]["tools"][0]["input_schema"]["additionalProperties"] is False
    assert turn.text == "Let me check." and turn.tool_calls[0].name == "get_customer"
    assert turn.usage.input_tokens == 120


def test_model_claiming_an_outcome_without_any_action_is_not_relayed() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([say("Done! Your money has been credited.")]))
    r = w.runtime.handle(session(), "did you fix it?")
    assert "credited" not in r.text and "haven't made any change" in r.text


def test_plain_answers_still_pass_through() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([say("Happy to help. Which payment is this about?")]))
    assert w.runtime.handle(session(), "hi").text == "Happy to help. Which payment is this about?"


def test_the_model_is_told_which_actions_exist_and_their_arguments() -> None:
    w = build_world(assistant_money=True, provider=ScriptedProvider([]))
    spec = next(t for t in w.toolbox.specs_for(session()) if t.name == "propose_action")
    assert spec.parameters["action"]["enum"] == ["refund_payment"]
    assert "refund_payment(payment_id, amount): Refund all or part" in spec.description
    assert "tier" not in spec.description  # what the policy would decide stays internal
    w.toolbox.allowed_actions = set()
    assert "propose_action" not in {t.name for t in w.toolbox.specs_for(session())}

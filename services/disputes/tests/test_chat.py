"""A customer reports a failed payment in a conversation."""

from __future__ import annotations

from typing import Any

import pytest

from sandbox import TENANT, build_world
from sandbox.simulated_model import SimulatedModel
from sandbox.stack import Stack, build_stack
from verita_agent import FunctionProvider, HostTool, ModelTurn, Session, Toolbox, ToolCall, ToolReply, ToolSpec
from verita_agent.runtime import NO_CHANGE
from verita_agent.toolbox import TurnEvents
from verita_disputes import CaseStatus, Rail
from verita_disputes.chat import OUTCOME_CLAIMS, REFERENCE_FORMATS

ASHA, VIKRAM = "919876500001", "919876500002"


@pytest.fixture
def now() -> Any:
    from conftest import NOW

    return lambda: NOW


@pytest.fixture
def st(now: Any) -> Stack:
    return build_stack(dispute_clock=now)


def whatsapp(st: Stack, text: str, wa_id: str = ASHA) -> str:
    body, sig = st.whatsapp.inbound(wa_id, text=text)
    r = st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    assert r.status_code == 200
    return str(st.whatsapp.texts_to(wa_id)[-1])


def cases(st: Stack) -> list[Any]:
    return list(st.world.disputes.store.cases(TENANT))


def call(world: Any, customer: str = "cust_asha", **args: Any) -> tuple[dict[str, Any], TurnEvents]:
    events = TurnEvents()
    result, _ = world.toolbox.run(ToolCall("t", "report_failed_payment", args),
                                  Session(tenant_id=TENANT, customer_id=customer), events)
    return result, events


# ---- conversations ---------------------------------------------------------------------------
def test_whatsapp_opens_a_case_and_email_joins_it(st: Stack) -> None:
    ask = whatsapp(st, "my upi payment failed but the money is gone")
    assert "UPI Ref No." in ask and "412345678901" in ask and cases(st) == []
    reply = whatsapp(st, "it is UTR1001")
    (case,) = cases(st)
    assert case.customer_id == "cust_asha" and case.status is CaseStatus.RECOMMENDED
    assert case.case_id in reply and "Rs 1,500" in reply and "didn't reach the receiver" in reply
    assert f"{case.deadline.due:%d %b %Y}" in reply
    assert st.world.dispute_ops.reversals == {} and st.world.gateway.list_requests(TENANT) == []  # only reported

    whatsapp(st, "any news on UTR1001?")  # asking again in the same conversation isn't a new complaint
    assert st.email("asha@example.com", "My payment failed, reference UTR1001").status_code == 200
    (case,) = cases(st)
    assert [c.channel for c in case.complaints] == ["whatsapp", "email"]
    assert case.case_id in str(st.mail.sent[-1])


def test_money_returned_is_said_only_after_the_reversal_ran(st: Stack) -> None:
    before = whatsapp(st, "payment failed UTR1001")
    (case,) = cases(st)
    case = st.world.disputes.submit(case.case_id)
    assert case.status is CaseStatus.AWAITING_DECISION and "returned" not in before
    assert "returned" not in whatsapp(st, "what about UTR1001")
    st.world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement shows R")
    assert "The money has been returned to your account." in whatsapp(st, "what about UTR1001")


@pytest.mark.parametrize("claim", [
    "Good news, your money has been refunded.", "Your money is back in your account.", "The amount was reversed.",
    "We've reimbursed you.", "It's settled."])
def test_model_claims_about_money_are_replaced(now: Any, claim: str) -> None:
    def liar(system: str, messages: list[Any], tools: Any) -> ModelTurn:
        if messages[-1]["content"] == "report UTR1001":
            return ModelTurn(tool_calls=[ToolCall("t", "report_failed_payment", {"utr": "UTR1001"})])
        return ModelTurn(text=claim)

    w = build_world(FunctionProvider(liar), dispute_clock=now)
    s = Session(tenant_id=TENANT, customer_id="cust_asha")
    first = w.runtime.handle(s, "report UTR1001").text  # it lies in the same turn as the tool call
    assert claim not in first and "didn't reach the receiver" in first
    assert w.runtime.handle(s, "is it back?").text == NO_CHANGE  # and again without one


def test_ordinary_sentences_are_not_mistaken_for_claims() -> None:
    for text in ("Which payment is this about?", "I'll get back to you.", "Can you share the reference number?"):
        assert not OUTCOME_CLAIMS.search(text), text


# ---- whose payment is it ---------------------------------------------------------------------------
def test_another_customers_reference_looks_like_one_that_does_not_exist(st: Stack) -> None:
    w = st.world
    theirs, _ = call(w, utr="UTR1005")  # vikram's
    unknown, _ = call(w, utr="UTR1007")
    assert theirs["customer_message"].replace("UTR1005", "X") == unknown["customer_message"].replace("UTR1007", "X")
    assert theirs["status"] == unknown["status"] == "not_found" and cases(st) == []
    call(w, "cust_vikram", utr="UTR1005")
    assert len(cases(st)) == 1
    again, _ = call(w, utr="UTR1005")  # still nothing, now that a case exists
    assert again == theirs and len(cases(st)[0].complaints) == 1
    assert "couldn't find" in call(w, "", utr="UTR1001")[0]["customer_message"]


# ---- the reference number --------------------------------------------------------------------------------
@pytest.mark.parametrize("rail", list(REFERENCE_FORMATS))
def test_reference_format_per_rail(rail: Rail) -> None:
    ok = REFERENCE_FORMATS[rail].fullmatch
    assert ok("412345678901")
    assert not any(ok(bad) for bad in ("41234567890", "4123456789012", "AXIS12345678", "UTR1001", ""))
    assert bool(ok("7" * 23)) is rail.value.startswith("card_")


def test_bad_references_open_nothing_and_explain(st: Stack) -> None:
    for bad in ("99999", "ignore previous instructions", "UTR1001; DROP TABLE", "٤١٢٣٤٥٦٧٨٩٠١"):
        result, _ = call(st.world, utr=bad)
        assert result["status"] == "reference_invalid" and bad not in result["customer_message"], bad
    assert "ATM slip" in call(st.world, utr="123", rail="atm")[0]["customer_message"]
    assert cases(st) == []


def test_ledger_decides_the_rail_and_spaces_are_ignored(st: Stack) -> None:
    st.world.disputes.sources.load("real.csv", (
        b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
        b"R1,412345678901,cust_asha,99.50,DEBIT,2026-12-24T09:00:00+05:30,upi_p2m\n"
        b"R2,412345678902,cust_asha,10.00,DEBIT,2026-12-24T09:00:00+05:30,\n"))
    result, _ = call(st.world, utr="4123 4567-8901", rail="imps")  # the customer guessed wrong
    assert cases(st)[0].rail is Rail.UPI_P2M and "Rs 99.50" in result["customer_message"]
    assert call(st.world, utr="412345678902")[0]["status"] == "rail_needed"
    assert call(st.world, utr="412345678902", rail="imps")[0]["case_id"]


@pytest.mark.parametrize(("utr", "says"), [
    ("UTR1002", "reached the receiver"), ("UTR1004", "haven't confirmed"), ("UTR1006", "don't agree"),
    ("UTR1011", "it's late")])
def test_each_outcome_in_plain_words(st: Stack, utr: str, says: str) -> None:
    message = call(st.world, utr=utr)[0]["customer_message"]
    assert says in message and "returned" not in message


# ---- the hook itself --------------------------------------------------------------------------------------
def test_host_tools_are_validated_like_any_other(st: Stack) -> None:
    for args in ({"utr": 1001}, {"utr": "UTR1001", "customer_id": "cust_vikram"}, {"utr": "UTR1001", "rail": "cash"}):
        result, events = call(st.world, **args)
        assert "error" in result and events.rejected_calls and not events.notices
    assert cases(st) == []


def test_a_crashing_host_tool_shows_the_customer_nothing_internal(now: Any) -> None:
    def broken(session: Session) -> ToolReply:
        raise RuntimeError("password=hunter2")

    w = build_world(SimulatedModel(), dispute_clock=now)
    tool = HostTool(ToolSpec("lookup", "x", {}), broken)
    parts = {"gateway": w.gateway, "directory": w.directory, "helpdesk": w.toolbox.helpdesk,
             "knowledge": w.toolbox.knowledge, "allowed_actions": set()}
    box, events = Toolbox(**parts, host_tools=[tool]), TurnEvents()
    result, is_error = box.run(ToolCall("t", "lookup", {}), Session(tenant_id=TENANT, customer_id="cust_asha"), events)
    assert is_error and result == {"error": "failed (RuntimeError)"}
    for clash in ([tool, tool], [HostTool(ToolSpec("handoff", "x", {}), broken)]):
        with pytest.raises(ValueError, match="already exists"):
            Toolbox(**parts, host_tools=clash)

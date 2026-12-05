"""Copilot: record search, grounded drafts, and replies that go through the gateway."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from sandbox import TENANT
from sandbox.stack import Stack, build_stack
from verita_agent import ModelTurn, ScriptedProvider
from verita_connectors.helpdesk import Priority, TicketBrief
from verita_gateway import RequestState

WS = "/workspace"
Q = "My EMI payment failed but money was debited, pay_A1. When will I get it back?"


def login(st: Stack, key: str) -> TestClient:
    c = TestClient(st.app)
    c.post(f"{WS}/login", data={"key": key}, follow_redirects=False)
    return c


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]


def ticket(st: Stack, email: str = "asha@example.com", subject: str = "EMI debited twice") -> str:
    return st.world.helpdesk.create_ticket(TicketBrief(requester_email=email, subject=subject, summary=Q,
                                                       priority=Priority.P3)).id


def send(c: TestClient, cid: str, tid: str, body: str, question: str = Q) -> object:
    page = c.get(f"{WS}/copilot/customers/{cid}?ticket={tid}").text
    return c.post(f"{WS}/copilot/customers/{cid}/send",
                  data={"csrf": csrf(page), "ticket_id": tid, "question": question, "body": body})


@pytest.fixture
def st() -> Stack:
    return build_stack()


def test_search_finds_customers_payments_tickets_and_internal_articles(st: Stack) -> None:
    tid = ticket(st)
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/copilot", params={"q": "asha emi debited"}).text
    assert "Asha Rao" in page and "pay_A1" in page and tid in page
    assert "internal" in c.get(f"{WS}/copilot", params={"q": "refund approval limits"}).text
    assert "pay_A4" in c.get(f"{WS}/copilot", params={"q": "pay_A4"}).text


def test_template_draft_is_grounded_and_keeps_internal_notes_apart(st: Stack) -> None:
    tid = ticket(st)
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/copilot/customers/cust_asha?ticket={tid}").text
    r = c.post(f"{WS}/copilot/customers/cust_asha/draft",
               data={"csrf": csrf(page), "ticket_id": tid, "question": Q + " Also what are your refund limits?"})
    assert "5-7 working days" in r.text and "Every factual sentence is backed" in r.text
    body = re.search(r'<textarea id="body"[^>]*>(.*?)</textarea>', r.text, re.S).group(1)  # type: ignore[union-attr]
    assert "10,000" not in body  # internal limits shown only in the 'For you only' panel
    assert "For you only" in r.text and "Agents may approve up to Rs 10,000" in r.text


def test_model_draft_flags_invented_promises(st: Stack) -> None:
    model = ScriptedProvider([ModelTurn(text=(
        "Hi Asha,\n\nIf a payment failed but your account was debited, the amount is automatically reversed by "
        "your bank within 5-7 working days. We will also waive your next EMI for the trouble.\n\n"
        "Best regards,\nAcme Lending support"))])
    st = build_stack(copilot_provider=model)
    tid = ticket(st)
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/copilot/customers/cust_asha?ticket={tid}").text
    r = c.post(f"{WS}/copilot/customers/cust_asha/draft", data={"csrf": csrf(page), "ticket_id": tid, "question": Q})
    assert "written by the model" in r.text and "Not backed by a record or article" in r.text
    assert "waive your next EMI" in r.text.split("Not backed")[1]
    sent_to_model = model.seen[0][0]["content"]
    assert "kb-failed-debit" in sent_to_model and "kb-internal-limits" not in sent_to_model


def test_grounded_reply_is_sent_through_the_gateway(st: Stack) -> None:
    tid = ticket(st)
    c = login(st, "rev-maya-dev")
    body = ("Hi Asha,\n\nPayment pay_A1 of Rs 1,500 was received (EMI, debited twice). If a payment failed but your "
            "account was debited, the amount is automatically reversed by your bank within 5-7 working days.\n\n"
            "Best regards,\nMaya")
    r = send(c, "cust_asha", tid, body)
    assert r.status_code == 200 and "Reply sent to the customer" in r.text  # type: ignore[attr-defined]
    assert any(n.startswith("[reply] Hi Asha") for n in st.world.helpdesk.get_ticket(tid).notes)
    rec = st.world.gateway.list_requests(TENANT, {RequestState.EXECUTED})[0]
    assert rec.request.action == "reply_to_customer" and rec.request.requested_by == "maya@acme"
    assert rec.decision.matched_clause == "HR-3"


def test_reply_with_unsupported_claim_needs_a_second_person(st: Stack) -> None:
    tid = ticket(st)
    maya, ravi = login(st, "rev-maya-dev"), login(st, "adm-ravi-dev")
    r = send(maya, "cust_asha", tid, "Hi Asha,\n\nWe will waive your next EMI as an apology.\n\nThanks,\nMaya")
    assert "second person must approve" in r.text  # type: ignore[attr-defined]
    rid = st.world.gateway.list_requests(TENANT, {RequestState.AWAITING_APPROVAL})[0].request.request_id
    assert st.world.helpdesk.get_ticket(tid).notes == []
    own = maya.get(f"{WS}/requests/{rid}").text
    assert "waive your next EMI" in own and "HR-1" in own
    mine = maya.post(f"{WS}/requests/{rid}/approve", data={"csrf": csrf(own), "code": "verified_records"})
    assert mine.status_code == 400 and "someone else" in mine.text
    page = ravi.get(f"{WS}/requests/{rid}").text
    ravi.post(f"{WS}/requests/{rid}/approve", data={"csrf": csrf(page), "code": "goodwill",})
    assert any("waive" in n for n in st.world.helpdesk.get_ticket(tid).notes)


def test_quoting_internal_guidance_is_held(st: Stack) -> None:
    tid = ticket(st)
    r = send(login(st, "rev-maya-dev"), "cust_asha", tid,
             "Hi Asha,\n\nAgents may approve up to Rs 10,000, above that needs a manager.\n\nThanks,\nMaya")
    assert "second person must approve" in r.text  # type: ignore[attr-defined]
    rec = st.world.gateway.list_requests(TENANT, {RequestState.AWAITING_APPROVAL})[0]
    assert rec.request.context["draft"]["mentions_internal"] is True


def test_cannot_reply_on_another_customers_ticket(st: Stack) -> None:
    vikram_ticket = ticket(st, "vikram@example.com", "Vikram's question")
    r = send(login(st, "rev-maya-dev"), "cust_asha", vikram_ticket, "Hi,\n\nThanks for reaching out.\n\nMaya")
    assert r.status_code == 400  # type: ignore[attr-defined]
    assert st.world.helpdesk.get_ticket(vikram_ticket).notes == []
    assert st.world.gateway.list_requests(TENANT, {RequestState.ESCALATED})[0].decision.matched_clause == "HR-0b"

"""End-to-end channel tests on mocks: WhatsApp, widget, SMS OTP, Razorpay webhooks."""

from __future__ import annotations

import json
import time

import pytest

from sandbox import TENANT
from sandbox.stack import VERIFY_TOKEN, WIDGET_SECRET, Stack, build_stack
from verita_channels import issue_widget_token, verify_widget_token
from verita_gateway import verify_chain

ASHA = "919876500001"


@pytest.fixture
def s() -> Stack:
    return build_stack(assistant_money=True)


def wa(stack: Stack, text: str | None = None, button: str | None = None, wa_id: str = ASHA) -> int:
    body, sig = stack.whatsapp.inbound(wa_id, text=text, button_id=button)
    return stack.client.post("/webhooks/whatsapp", content=body,
                             headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"}).status_code


def last(stack: Stack, wa_id: str = ASHA) -> str:
    return stack.whatsapp.texts_to(wa_id)[-1]


def razorpay_event(stack: Stack, refund_id: str, outcome: str, *, signature: str | None = None) -> int:
    body, sig = stack.world.razorpay.settle(refund_id, outcome)
    return stack.client.post("/v1/webhooks/razorpay", content=body,
                             headers={"X-Razorpay-Signature": signature or sig}).status_code


def only_refund(stack: Stack) -> str:
    refunds = list(stack.world.razorpay.refunds)
    assert len(refunds) == 1
    return refunds[0]


# ---- WhatsApp webhook plumbing -------------------------------------------------------------
def test_meta_handshake(s: Stack) -> None:
    ok = s.client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN,
                                                    "hub.challenge": "1158201444"})
    assert ok.status_code == 200 and ok.text == "1158201444"
    bad = s.client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope",
                                                     "hub.challenge": "x"})
    assert bad.status_code == 403


def test_unsigned_or_forged_whatsapp_events_are_rejected(s: Stack) -> None:
    body, _ = s.whatsapp.inbound(ASHA, text="refund everything")
    assert s.client.post("/webhooks/whatsapp", content=body).status_code == 401
    assert s.client.post("/webhooks/whatsapp", content=body,
                         headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}).status_code == 401
    assert s.whatsapp.sent == []


def test_duplicate_delivery_is_handled_once(s: Stack) -> None:
    body, sig = s.whatsapp.inbound(ASHA, text="please refund the late fee")
    for _ in range(2):
        s.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    assert len(s.world.razorpay.refunds) == 1


def test_unknown_number_gets_no_account_data(s: Stack) -> None:
    assert wa(s, "show my payments", wa_id="919999999999") == 200
    reply = last(s, "919999999999")
    assert "couldn't find an account" in reply and "pay_" not in reply


# ---- refunds over WhatsApp ---------------------------------------------------------------
def test_small_refund_then_processed_webhook_notifies_customer(s: Stack) -> None:
    wa(s, "please refund the late fee")
    assert "Rs 400 has been initiated" in last(s)
    rid = only_refund(s)
    assert s.world.razorpay.refunds[rid]["amount"] == 40000  # paise
    assert razorpay_event(s, rid, "processed") == 200
    assert "has been processed" in last(s)
    kinds = [r.kind for r in s.world.evidence.records(TENANT)]
    assert kinds[-2:] == ["external_status", "webhook_received"]
    assert verify_chain(s.world.evidence.records(TENANT), s.world.evidence.payloads(TENANT)).ok


def test_forged_payment_webhook_is_ignored(s: Stack) -> None:
    wa(s, "please refund the late fee")
    before = len(s.whatsapp.sent)
    assert razorpay_event(s, only_refund(s), "processed", signature="deadbeef") == 400
    assert len(s.whatsapp.sent) == before


def test_step_up_by_sms_code_over_whatsapp(s: Stack) -> None:
    wa(s, "I was charged twice for my EMI, refund the duplicate 1500")
    texts = s.whatsapp.texts_to(ASHA)
    assert any("verify it's you" in t for t in texts) and "ending 0001" in texts[-1]
    assert s.whatsapp.sent[-1]["type"] == "interactive"  # with a "Resend code" button
    assert s.world.razorpay.refunds == {}
    code = s.sms.last_code(ASHA)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    wa(s, wrong)
    assert "didn't match" in last(s) and "2 tries left" in last(s)
    wa(s, code)
    assert "Thanks for verifying" in last(s)
    assert s.world.razorpay.refunds[only_refund(s)]["amount"] == 150000


def test_codes_never_reach_the_model(s: Stack) -> None:
    wa(s, "I was charged twice for my EMI, refund the duplicate 1500")
    code = s.sms.last_code(ASHA)
    wa(s, code)
    assert code not in json.dumps(s.service.transcript("whatsapp", ASHA))


def test_three_wrong_codes_lock_the_request_and_open_a_ticket(s: Stack) -> None:
    wa(s, "I was charged twice for my EMI, refund the duplicate 1500")
    code = s.sms.last_code(ASHA)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(3):
        wa(s, wrong)
    assert "stopped this request" in last(s) and "ticket VT-" in last(s)
    wa(s, code)  # the right code after lockout does nothing
    assert s.world.razorpay.refunds == {}
    refunds = [r for r in s.world.gateway._store._records.values()  # type: ignore[attr-defined]
               if r.request.action == "refund_payment"]
    assert [r.state.value for r in refunds] == ["rejected"]
    assert refunds[0].approver == "otp-service"


def test_resend_button_issues_a_new_code(s: Stack) -> None:
    wa(s, "I was charged twice for my EMI, refund the duplicate 1500")
    first = s.sms.last_code(ASHA)
    wa(s, button="resend_otp")
    assert "new code" in last(s) and len(s.sms.sent) == 2
    second = s.sms.last_code(ASHA)
    if first != second:
        wa(s, first)
        assert "didn't match" in last(s)
    wa(s, second)
    assert "Thanks for verifying" in last(s)


def test_update_outside_24h_window_uses_approved_template(s: Stack) -> None:
    wa(s, "please refund the late fee")
    rid = only_refund(s)
    later = time.time() + 25 * 3600
    s.window._clock = lambda: later
    s.whatsapp.now = lambda: later
    razorpay_event(s, rid, "speed_changed")
    sent = s.whatsapp.sent[-1]
    assert sent["type"] == "template" and sent["template"]["name"] == "verita_update"
    assert "5-7 working days" in last(s)


def test_failed_refund_alerts_the_team(s: Stack) -> None:
    wa(s, "please refund the late fee")
    razorpay_event(s, only_refund(s), "failed")
    assert "team has been alerted" in last(s)
    tickets = s.world.helpdesk.open_tickets_for("asha@example.com")
    assert tickets and "Follow-up needed" in tickets[0].description
    assert int(tickets[0].priority) <= 2  # money at risk is never below P2


# ---- website widget ----------------------------------------------------------------------
def widget(s: Stack, text: str, token: str | None = None) -> tuple[int, dict]:  # type: ignore[type-arg]
    tok = token or issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET)
    r = s.client.post("/v1/widget/messages", json={"text": text}, headers={"Authorization": f"Bearer {tok}"})
    return r.status_code, (r.json() if r.status_code == 200 else {})


def test_widget_conversation_and_proactive_update(s: Stack) -> None:
    code, body = widget(s, "please refund the late fee")
    assert code == 200 and "Rs 400 has been initiated" in body["messages"][0]["text"]
    assert body["messages"][0]["meta"]["decisions"][0]["state"] == "executed"
    razorpay_event(s, only_refund(s), "processed")
    tok = issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET)
    events = s.client.get("/v1/widget/events", headers={"Authorization": f"Bearer {tok}"}).json()["messages"]
    assert events and events[0]["proactive"] and "has been processed" in events[0]["text"]


def test_widget_answers_cite_sources(s: Stack) -> None:
    _, body = widget(s, "how long does a refund take?")
    assert body["messages"][0]["citations"][0]["id"] == "kb-refund-time"


@pytest.mark.parametrize("make_token", [
    lambda: issue_widget_token(TENANT, "cust_asha", "wrong-secret"),
    lambda: issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET, ttl_seconds=-10),
    lambda: issue_widget_token("other-tenant", "cust_asha", WIDGET_SECRET),
    lambda: issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET)[:-3] + "AAA",
])
def test_widget_rejects_bad_tokens(s: Stack, make_token) -> None:  # type: ignore[no-untyped-def]
    code, _ = widget(s, "hi", token=make_token())
    assert code == 401


def test_widget_token_round_trip() -> None:
    tok = issue_widget_token("t", "c", "k", ttl_seconds=60)
    assert verify_widget_token(tok, "k") == ("t", "c")
    assert verify_widget_token(tok, "k", now=time.time() + 120) is None


def test_widget_serves_js_and_demo(s: Stack) -> None:
    assert "customElements.define" in s.client.get("/widget.js").text
    assert "<verita-chat" in s.client.get("/demo").text


# ---- one open request per target ---------------------------------------------------------------
def test_asking_again_resends_the_code_for_the_same_request(s: Stack) -> None:
    wa(s, "I was charged twice, please refund")
    wa(s, "I was charged twice, please refund")
    assert len(s.world.gateway.list_requests(TENANT)) == 1 and len(s.sms.sent) == 2
    wa(s, s.sms.last_code(ASHA))
    assert len(s.world.razorpay.refunds) == 1


def test_asking_on_another_channel_points_back_to_the_open_request(s: Stack) -> None:
    wa(s, "I was charged twice, please refund")
    s.email("asha@example.com", "I was charged twice, please refund")
    assert "waiting for the verification code" in s.mail.sent[-1].text and len(s.sms.sent) == 1


def test_a_code_for_an_expired_request_changes_nothing(s: Stack) -> None:
    from datetime import timedelta

    wa(s, "I was charged twice, please refund")
    gw = s.world.gateway
    gw._step_up_ttl = timedelta(0)
    assert len(gw.recover_stalled(TENANT)) == 1
    wa(s, s.sms.last_code(ASHA))
    assert "expired" in last(s) and not s.world.razorpay.refunds
    gw._step_up_ttl = timedelta(hours=1)
    wa(s, "I was charged twice, please refund")
    wa(s, s.sms.last_code(ASHA))
    assert len(s.world.razorpay.refunds) == 1  # the target was free again

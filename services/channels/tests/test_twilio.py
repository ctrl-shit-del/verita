"""Twilio SMS sender on mocked HTTP: success, refusal, retries, and one-time codes that never leak."""

from __future__ import annotations

import base64
import json
import logging
import traceback
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from sandbox.stack import build_stack
from verita_channels import OtpService, SmsError, TwilioSmsSender

CODE_TEXT = "123456 is your Acme verification code."


def sender(*responses: Any) -> tuple[TwilioSmsSender, list[httpx.Request], list[float]]:
    queue, seen, waits = list(responses), [], []  # type: ignore[var-annotated]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[no-any-return]

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return TwilioSmsSender("AC1", "tok-secret", "+15005550006", client=client, sleep=waits.append), seen, waits


def test_success_is_form_encoded_with_basic_auth() -> None:
    s, seen, _ = sender(httpx.Response(201, json={"sid": "SM1", "status": "queued"}))
    s.send("919876500001", CODE_TEXT)
    req = seen[0]
    assert str(req.url) == "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages.json"
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"AC1:tok-secret").decode()
    assert req.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(req.content.decode()) == {"To": ["+919876500001"], "From": ["+15005550006"], "Body": [CODE_TEXT]}


@pytest.mark.parametrize("status", [400, 401, 429])
def test_4xx_is_an_error_without_retry(status: int) -> None:
    s, seen, waits = sender(httpx.Response(status, json={"code": 21211, "message": "'To' +919876500001 is invalid"}))
    with pytest.raises(SmsError, match=f"status {status}, code 21211") as e:
        s.send("+919876500001", CODE_TEXT)
    assert len(seen) == 1 and waits == [] and "98765" not in str(e.value)


def test_5xx_and_network_errors_retry_then_fail() -> None:
    s, seen, waits = sender(httpx.Response(503), httpx.ConnectTimeout("x"), httpx.Response(500, text="oops"))
    with pytest.raises(SmsError, match="after 3 attempts: status 500"):
        s.send("+919876500001", CODE_TEXT)
    assert len(seen) == 3 and waits == [0.5, 1.0]
    s, seen, _ = sender(httpx.Response(503), httpx.Response(201, json={}))
    s.send("+919876500001", CODE_TEXT)
    assert len(seen) == 2


def test_the_code_never_reaches_logs_or_errors(caplog: pytest.LogCaptureFixture) -> None:
    s, _, _ = sender(httpx.Response(201, json={}), httpx.ConnectError("x"), httpx.Response(400, text=CODE_TEXT))
    with caplog.at_level(logging.DEBUG):
        s.send("+919876500001", CODE_TEXT)
        with pytest.raises(SmsError) as e:
            s.send("+919876500001", CODE_TEXT)
    everything = caplog.text + "".join(traceback.format_exception(e.value)) + repr(s)
    assert "123456" not in everything and "tok-secret" not in everything


def test_bad_numbers_and_missing_settings() -> None:
    s, seen, _ = sender()
    for phone in ("98765", "not a phone", ""):
        with pytest.raises(SmsError, match="international format"):
            s.send(phone, CODE_TEXT)
    assert seen == []
    with pytest.raises(ValueError, match="TWILIO_AUTH_TOKEN, TWILIO_FROM"):
        TwilioSmsSender.from_env({"TWILIO_ACCOUNT_SID": "AC1"})


def test_failed_sms_lets_the_customer_ask_again() -> None:
    st = build_stack(assistant_money=True)
    twilio, seen, _ = sender(httpx.Response(400, json={"code": 1}), httpx.Response(201, json={}))
    st.service.otp = OtpService(twilio, brand="Acme")

    def wa(text: str) -> str:
        body, sig = st.whatsapp.inbound("919876500001", text=text)
        r = st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
        assert r.status_code == 200
        return st.whatsapp.texts_to("919876500001")[-1]

    assert "couldn't send your verification code" in wa("I was charged twice for my EMI, refund the duplicate 1500")
    assert st.world.razorpay.refunds == {}
    assert "new code" in wa("resend code")
    code = parse_qs(seen[-1].content.decode())["Body"][0][:6]
    assert "Thanks for verifying" in wa(code) and len(st.world.razorpay.refunds) == 1
    assert code not in json.dumps(st.service.transcript("whatsapp", "919876500001"))

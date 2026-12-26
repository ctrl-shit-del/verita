from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from verita_connectors.payments import (
    RazorpayError,
    RazorpayRefundConnector,
    customer_message,
    to_paise,
    verify_webhook,
)
from verita_connectors.payments.razorpay_mock import MockRazorpay, build_app
from verita_connectors.payments.webhook_router import parse_event
from verita_gateway import NotSent

KEY = "req_0123456789abcdef"


def setup() -> tuple[RazorpayRefundConnector, MockRazorpay, list[float]]:
    rz = MockRazorpay()
    rz.add_payment("pay_A1", 1500)
    sleeps: list[float] = []
    conn = RazorpayRefundConnector(rz.key_id, rz.key_secret, base_url="http://testserver",
                                   client=TestClient(build_app(rz)), sleep=sleeps.append)
    return conn, rz, sleeps


@pytest.mark.parametrize(("rupees", "paise"), [(1500, 150000), (499.5, 49950), ("12.345", 1235), (0.01, 1)])
def test_paise_conversion(rupees: object, paise: int) -> None:
    assert to_paise(rupees) == paise


@pytest.mark.parametrize("bad", [0, -5, "abc", None, 0.001])
def test_paise_conversion_rejects(bad: object) -> None:
    with pytest.raises(RazorpayError):
        to_paise(bad)


def test_refund_sends_paise_and_idempotency_key() -> None:
    conn, rz, _ = setup()
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    assert r.ok and r.reference and r.detail["amount"] == 400.0 and r.detail["status"] == "pending"
    stored = rz.refunds[r.reference]
    assert stored["amount"] == 40000 and stored["speed_requested"] == "optimum"
    assert stored["notes"]["verita_request"] == KEY


def test_retry_with_same_key_returns_the_same_refund() -> None:
    conn, rz, _ = setup()
    a = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    b = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    assert a.reference == b.reference and len(rz.refunds) == 1


def test_dropped_response_after_create_does_not_double_refund() -> None:
    conn, rz, sleeps = setup()
    rz.fail_next = ["drop_after_create"]
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    assert r.ok and len(rz.refunds) == 1 and sleeps  # retried with the same key, got the original


def test_same_key_different_body_is_rejected() -> None:
    conn, _, _ = setup()
    conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 500}, KEY)
    assert not r.ok and "same idempotency key" in (r.error or "")


def test_over_refund_is_rejected_by_provider() -> None:
    conn, _, _ = setup()
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 1600}, KEY)
    assert not r.ok and "greater than amount captured" in (r.error or "")


@pytest.mark.parametrize(("args", "key", "error"), [
    ({"payment_id": "pay_A1", "amount": -1}, KEY, "positive"),
    ({"payment_id": "pay_A1; drop table", "amount": 1}, KEY, "invalid payment id"),
    ({"payment_id": "pay_A1", "amount": 1}, "short", "idempotency key"),
])
def test_local_validation(args: dict[str, object], key: str, error: str) -> None:
    conn, rz, _ = setup()
    r = conn.execute("refund_payment", args, key)
    assert not r.ok and error in (r.error or "") and not rz.refunds


def test_persistent_server_errors() -> None:
    conn, rz, _ = setup()
    rz.fail_next = ["500", "500", "500"]
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 1}, KEY)
    assert not r.ok and "unavailable after 3 attempts" in (r.error or "")
    assert r.outcome_unknown  # a 500 may come after the refund was created
    assert not conn.execute("refund_payment", {"payment_id": "pay_nope", "amount": 1}, KEY).outcome_unknown


def test_webhook_signature_and_events() -> None:
    conn, rz, _ = setup()
    r = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    body, sig = rz.settle(r.reference or "", "processed")
    assert verify_webhook(body, sig, rz.webhook_secret)
    assert not verify_webhook(body, sig, "wrong-secret")
    assert not verify_webhook(body.replace(b"40000", b"4000000"), sig, rz.webhook_secret)
    ev = parse_event(body)
    assert ev and ev.event == "refund.processed" and ev.amount == 400.0
    assert "has been processed" in (customer_message(ev.event, ev.amount) or "")


def test_failed_and_speed_changed_messages() -> None:
    conn, rz, _ = setup()
    a = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    slow = parse_event(rz.settle(a.reference or "", "speed_changed")[0])
    assert slow and "5-7 working days" in (customer_message(slow.event, slow.amount) or "")
    failed = parse_event(rz.settle(a.reference or "", "failed")[0])
    assert failed and "team has been alerted" in (customer_message(failed.event, failed.amount) or "")


# ---- status check ------------------------------------------------------------------------
def test_check_finds_the_refund_an_attempt_created() -> None:
    conn, rz, _ = setup()
    args = {"payment_id": "pay_A1", "amount": 400}
    before = conn.check("refund_payment", args, KEY)
    assert before is not None and before.found is False and rz.refunds == {}
    conn.execute("refund_payment", args, "req_someone_else")
    ref = conn.execute("refund_payment", args, KEY).reference
    after = conn.check("refund_payment", args, KEY)
    assert after is not None and after.found and after.reference == ref
    rz.settle(str(ref), "failed")  # created, then refused by the bank: the money didn't move
    failed = conn.check("refund_payment", args, KEY)
    assert failed is not None and failed.found is False and failed.reference == ref


def test_check_admits_when_it_cannot_tell() -> None:
    _, rz, _ = setup()
    wrong = RazorpayRefundConnector(rz.key_id, "nope", base_url="http://testserver", client=TestClient(build_app(rz)))
    res = wrong.check("refund_payment", {"payment_id": "pay_A1"}, KEY)
    assert res is not None and res.found is None and "http 401" in res.detail
    conn = RazorpayRefundConnector(rz.key_id, rz.key_secret, base_url="http://testserver",
                                   client=TestClient(build_app(rz)))
    assert conn.check("something_else", {}, KEY) is None


def test_check_looks_through_every_page() -> None:
    conn, _, _ = setup()
    conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 1}, KEY)
    for i in range(250):
        conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 1}, f"req_{i:010d}")
    found = conn.check("refund_payment", {"payment_id": "pay_A1"}, KEY)  # the oldest, so on the last page
    missing = conn.check("refund_payment", {"payment_id": "pay_A1"}, "req_not_there")
    assert found is not None and found.found and missing is not None and missing.found is False
    assert len(conn.paid_back("refund_payment", "pay_A1")) == 251


# ---- not sent, refused, or unknown -------------------------------------------------------------
class Wire:
    """Answers each POST with the next scripted error or response; GET goes to the mock."""

    def __init__(self, rz: MockRazorpay, *script: Any) -> None:
        self.real, self.script, self.posts = TestClient(build_app(rz)), list(script), 0

    def post(self, url: str, **kw: Any) -> Any:
        self.posts += 1
        step = self.script.pop(0) if self.script else None
        if step == "lost":  # it arrives, the answer doesn't
            self.real.post(url, **kw)
            raise httpx.ReadTimeout("slow")
        if isinstance(step, Exception):
            raise step
        return httpx.Response(step, json={"error": {"description": "no"}}) if step else self.real.post(url, **kw)

    def get(self, url: str, **kw: Any) -> Any:
        return self.real.get(url, **kw)


def wired(*script: Any) -> tuple[Any, MockRazorpay, Wire]:
    rz = MockRazorpay()
    rz.add_payment("pay_A1", 1500)
    wire = Wire(rz, *script)
    conn = RazorpayRefundConnector(rz.key_id, rz.key_secret, base_url="http://testserver", client=wire,  # type: ignore[arg-type]
                                   sleep=lambda _s: None)
    return conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY), rz, wire


@pytest.mark.parametrize("script", [
    [httpx.ConnectError("refused")] * 3, [httpx.ConnectTimeout("slow")] * 3, [429] * 3, [400], [401], [403]])
def test_nothing_was_refunded_so_it_fails(script: list[Any]) -> None:
    r, rz, _ = wired(*script)
    assert not r.ok and not r.outcome_unknown and not rz.refunds


@pytest.mark.parametrize("script", [
    [httpx.ReadTimeout("slow")] * 3, [httpx.ReadError("reset")] * 3, [httpx.WriteError("reset")] * 3, [502] * 3,
    [408] * 3, [409] * 3, [httpx.ReadTimeout("slow"), 400], [500, httpx.ConnectError("refused"), 401]])
def test_it_may_have_been_refunded_so_it_is_unknown(script: list[Any]) -> None:
    r, _, wire = wired(*script)
    assert not r.ok and r.outcome_unknown and wire.posts == len(script)


def test_the_status_check_settles_an_unclear_refund() -> None:
    r, rz, _ = wired("lost", 503, 503)
    assert r.ok and r.reference in rz.refunds and r.detail["confirmed_by"] == "status check"
    assert len(rz.refunds) == 1


def test_missing_keys_fail_before_anything_is_sent() -> None:
    with pytest.raises(NotSent, match="not configured"):
        RazorpayRefundConnector("", "").execute("refund_payment", {"payment_id": "pay_A1", "amount": 1}, KEY)

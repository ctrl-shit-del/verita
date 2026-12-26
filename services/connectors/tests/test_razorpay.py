from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from verita_connectors.payments import (
    RazorpayError,
    RazorpayRefundConnector,
    customer_message,
    parse_refund_event,
    to_paise,
    verify_webhook,
)
from verita_connectors.payments.razorpay_mock import MockRazorpay, build_app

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
    ev = parse_refund_event(body)
    assert ev and ev.event == "refund.processed" and ev.amount == 400.0
    assert "has been processed" in (customer_message(ev) or "")


def test_failed_and_speed_changed_messages() -> None:
    conn, rz, _ = setup()
    a = conn.execute("refund_payment", {"payment_id": "pay_A1", "amount": 400}, KEY)
    slow = parse_refund_event(rz.settle(a.reference or "", "speed_changed")[0])
    assert slow and "5-7 working days" in (customer_message(slow) or "")
    failed = parse_refund_event(rz.settle(a.reference or "", "failed")[0])
    assert failed and "team has been alerted" in (customer_message(failed) or "")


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
    assert res is not None and res.found is None and res.detail == "http 401"
    rz.refunds = {f"r{i}": {"id": f"r{i}", "payment_id": "pay_A1", "notes": []} for i in range(100)}
    conn = RazorpayRefundConnector(rz.key_id, rz.key_secret, base_url="http://testserver",
                                   client=TestClient(build_app(rz)))
    full = conn.check("refund_payment", {"payment_id": "pay_A1"}, KEY)
    assert full is not None and full.found is None
    assert conn.check("something_else", {}, KEY) is None

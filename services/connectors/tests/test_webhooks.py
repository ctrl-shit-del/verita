"""POST /v1/webhooks/razorpay: what gets in, what it changes, and what a repeat does."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sandbox import TENANT
from sandbox.stack import Stack, build_stack
from verita_connectors.payments import sign_webhook
from verita_connectors.payments.webhook_router import MAX_BODY, PATH, build_razorpay_router, parse_event, tenant_for
from verita_connectors.setup import connectors_from_env, webhooks_from_env
from verita_connectors.webhooks import InMemoryWebhookEvents
from verita_disputes import CaseStatus, Complaint, Rail
from verita_gateway import DecisionRequest, RequestState, Tier, verify_chain

REFUND = "refund_payment"


@pytest.fixture
def st() -> Stack:
    return build_stack(assistant_money=True)


def refund(st: Stack, amount: float = 400, payment: str = "pay_A3") -> str:
    gw = st.world.gateway
    out = gw.decide(DecisionRequest(tenant_id=TENANT, action=REFUND, subject="cust_asha",
                                    args={"payment_id": payment, "amount": amount}))
    rid = out.decision.request_id
    token = out.token or (gw.approve(TENANT, rid, approver="ravi@acme", reason="ok")
                          if out.state is RequestState.AWAITING_APPROVAL
                          else gw.confirm_step_up(TENANT, rid, method="test"))
    assert gw.execute(TENANT, rid, token=token, idempotency_key=rid).ok
    return rid


def send(st: Stack, body: bytes, sig: str | None, event_id: str = "evt_1") -> Any:
    headers = {"X-Razorpay-Event-Id": event_id.encode()}
    if sig is not None:
        headers["X-Razorpay-Signature"] = sig.encode()  # bytes, so a header that isn't ASCII gets through
    return st.client.post(PATH, content=body, headers=headers)


def footprint(st: Stack) -> tuple[Any, ...]:
    w = st.world
    return (len(w.evidence.records(TENANT)), len(w.disputes.sources.records), len(w.disputes.sources.files),
            [(r.request.request_id, r.state) for r in w.gateway.list_requests(TENANT)])


def test_a_valid_event_is_recorded_with_its_hash(st: Stack) -> None:
    rid = refund(st)
    ref = st.world.gateway.get(TENANT, rid).result.reference
    body, sig = st.world.razorpay.settle(ref, "processed")
    assert send(st, body, sig).json() == {"ok": True}
    last = st.world.evidence.payloads(TENANT)[len(st.world.evidence.records(TENANT))]
    assert last["payload_sha256"] == parse_event(body).body_sha256 and last["event_id"] == "evt_1"  # type: ignore[union-attr]
    assert st.world.gateway.get(TENANT, rid).state is RequestState.EXECUTED
    assert "void@razorpay.com" not in json.dumps(st.world.evidence.payloads(TENANT))


def test_unsigned_tampered_and_malformed_events_change_nothing(st: Stack) -> None:
    refund(st)
    rz = st.world.razorpay
    body, sig = rz.settle(next(iter(rz.refunds)), "failed")
    before = footprint(st)
    ref = next(iter(rz.refunds))

    def signed(raw: bytes) -> tuple[bytes, str]:
        return raw, sign_webhook(raw, rz.webhook_secret)

    doc = json.loads(body)
    other_payment = {**doc["payload"]["payment"]["entity"], "id": "pay_other"}
    bad = [(body, None), (body, ""), (body, "deadbeef"), (body, "é" * 64), (body, sign_webhook(body, "wrong")),
           (body.replace(b"40000", b"40001"), sig), (body + b" ", sig), signed(b""), signed(b"{"), signed(b"[]"),
           signed(b"\xff"), signed(b'{"event": "refund.failed"}'),
           signed(b'{"event":"refund.failed","payload":{"refund":{"entity":{"id":"%s"}}}}' % ref.encode()),
           signed(json.dumps({**doc, "payload": {**doc["payload"], "payment": {"entity": other_payment}}}).encode())]
    for raw, signature in bad:
        assert send(st, raw, signature).status_code == 400, raw[:60]
    assert send(st, b"x" * (MAX_BODY + 1), "y").status_code == 413
    assert send(st, *signed(b'{"event": "order.paid", "payload": {}}')).status_code == 200  # authentic, not used
    assert footprint(st) == before


def test_a_replay_is_a_no_op_and_recorded_once(st: Stack) -> None:
    refund(st)
    body, sig = st.world.razorpay.settle(next(iter(st.world.razorpay.refunds)), "failed")
    assert send(st, body, sig).json() == {"ok": True}
    before = footprint(st)
    assert send(st, body, sig).json() == {"ok": True, "duplicate": True}
    assert send(st, body, sig, "evt_new").json()["duplicate"]  # the id isn't signed; the body is
    body2, _ = st.world.razorpay.settle(next(iter(st.world.razorpay.refunds)), "failed")
    assert send(st, body2 + b" ", sign_webhook(body2 + b" ", st.world.razorpay.webhook_secret)).json()["duplicate"]
    assert footprint(st) == before


def test_a_failed_refund_frees_the_amount_and_the_policy_decides_the_next_one(st: Stack) -> None:
    rid = refund(st, 400)
    ask = DecisionRequest(tenant_id=TENANT, action=REFUND, subject="cust_asha",
                          args={"payment_id": "pay_A3", "amount": 400})
    assert st.world.gateway.decide(ask).decision.matched_clause == "RF-7"  # nothing is left
    ref = st.world.gateway.get(TENANT, rid).result.reference
    assert send(st, *st.world.razorpay.settle(ref, "failed")).status_code == 200
    rec = st.world.gateway.get(TENANT, rid)
    assert rec.state is RequestState.REVERSED_BY_PROVIDER and rec.result and rec.result.reference == ref
    again = st.world.gateway.decide(ask.model_copy(update={"request_id": "req_second_try_1"}))
    assert again.decision.tier < Tier.ESCALATE and not again.repeat
    assert len(st.world.razorpay.refunds) == 1  # the event itself moved nothing
    assert verify_chain(st.world.evidence.records(TENANT), st.world.evidence.payloads(TENANT)).ok


def test_a_mismatched_amount_goes_to_a_person(st: Stack) -> None:
    rid = refund(st, 400)
    rz = st.world.razorpay
    ref = next(iter(rz.refunds))
    rz.refunds[ref]["amount"] = 39900
    assert send(st, *rz.settle(ref, "failed")).status_code == 200
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION


def test_an_event_that_could_not_be_handled_is_sent_again(st: Stack) -> None:
    calls: list[str] = []

    class Flaky:
        tenant_id = TENANT

        def __call__(self, ev: Any, event_id: str) -> None:
            calls.append(ev.event)
            if len(calls) == 1:
                raise ConnectionError

    rz = st.world.razorpay
    refund(st)
    app = FastAPI()
    app.include_router(build_razorpay_router(rz.webhook_secret, Flaky()))  # type: ignore[arg-type]
    client, (body, sig) = TestClient(app), rz.settle(next(iter(rz.refunds)), "failed")
    codes = [client.post(PATH, content=body, headers={"X-Razorpay-Signature": sig}).status_code for _ in range(3)]
    assert codes == [503, 200, 200] and len(calls) == 2


def test_an_event_in_progress_is_not_handled_twice() -> None:
    now = [0.0]
    ev = InMemoryWebhookEvents(busy_seconds=10, clock=lambda: now[0])
    assert ev.claim("t", "p", "e", "h") == "new" and ev.claim("t", "p", "e", "h") == "busy"
    assert ev.claim("t2", "p", "e", "h") == "new"
    now[0] = 11
    assert ev.claim("t", "p", "e", "h") == "new"  # whoever had it is gone
    ev.finish("t", "p", "h")
    assert ev.claim("t", "p", "", "h") == "done" and ev.claim("t", "p", "e", "h2") == "done"


def captured(st: Stack, name: str, payment: str) -> None:
    rz = st.world.razorpay
    assert send(st, *rz.event(name, payment=rz.payment(payment)), event_id=name).status_code == 200


def test_payment_events_update_the_facts_and_a_late_failure_does_not_undo_a_capture(st: Stack) -> None:
    rz = st.world.razorpay
    rz.add_payment("pay_X1", 500, rrn="635800000077", status="failed")
    captured(st, "payment.failed", "pay_X1")
    sources = st.world.disputes.sources
    sources.load("ledger_x.csv", b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
                                 b"L9,635800000077,cust_asha,500.00,DEBIT,2026-12-24T10:00:00+05:30,upi_p2m")
    assert sources.reconcile("635800000077").statuses["gateway"] == "failed"
    old = rz.event("payment.failed", payment={**rz.payment("pay_X1"), "error_reason": "timeout"})
    rz.payments["pay_X1"]["status"] = "captured"
    captured(st, "payment.captured", "pay_X1")
    assert send(st, *old, event_id="late").status_code == 200
    assert sources.reconcile("635800000077").statuses["gateway"] == "success"


def test_a_refund_that_fails_later_opens_the_case_again(st: Stack) -> None:
    rz, svc = st.world.razorpay, st.world.disputes
    rz.payments["pay_A3"]["rrn"] = "635800000088"
    svc.sources.load("ledger_r.csv", b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
                                     b"L9,635800000088,cust_asha,400.00,DEBIT,2026-12-24T10:00:00+05:30,upi_p2m")
    refund(st, 400)
    ref = next(iter(rz.refunds))
    assert send(st, *rz.settle(ref, "processed"), event_id="p").status_code == 200
    case = svc.intake(Complaint(channel="app", reference="c1", customer_id="cust_asha"), utr="635800000088",
                      rail=Rail.UPI_P2M)
    assert svc.submit(case.case_id).status is CaseStatus.RESOLVED  # the refund shows, so there is nothing to do
    assert send(st, *rz.settle(ref, "failed"), event_id="f").status_code == 200
    case = svc.get(case.case_id)
    assert case.status is CaseStatus.RECOMMENDED and case.resolution is None and case.resolved_on is None
    assert [h["event"] for h in case.history][-3:] == ["refund_failed", "reopened", "recommended"]
    n = len(case.history)
    svc.reopen(case.case_id, ref)
    assert len(svc.get(case.case_id).history) == n


def test_a_late_processed_event_does_not_tell_the_customer_it_worked(st: Stack) -> None:
    body, sig = st.whatsapp.inbound("919876500001", text="please refund the late fee")
    st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    rz = st.world.razorpay
    ref = next(iter(rz.refunds))
    rz.payments["pay_A3"]["rrn"] = "635800000099"
    late = rz.settle(ref, "processed")
    send(st, *rz.settle(ref, "failed"), event_id="f")
    told = st.whatsapp.texts_to("919876500001")
    send(st, *late, event_id="p")
    assert st.whatsapp.texts_to("919876500001") == told and "couldn't be completed" in told[-1]


# ---- configuration ---------------------------------------------------------------------------
def test_configuration_from_the_environment(st: Stack, caplog: pytest.LogCaptureFixture) -> None:
    gw = st.world.gateway
    assert webhooks_from_env({}, gw, InMemoryWebhookEvents()) == []
    assert len(webhooks_from_env({"RAZORPAY_WEBHOOK_SECRET": "s"}, gw, InMemoryWebhookEvents())) == 1
    with pytest.raises(ValueError, match="secret is empty"):
        build_razorpay_router(" ", None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="RAZORPAY_TENANT"):
        tenant_for({}, ["a", "b"])
    with pytest.raises(ValueError, match="RAZORPAY_TENANT"):
        tenant_for({"RAZORPAY_TENANT": "c"}, ["a", "b"])
    assert tenant_for({"RAZORPAY_TENANT": "b"}, ["a", "b"]) == "b" and tenant_for({}, ["a"]) == "a"
    keys = {"RAZORPAY_KEY_ID": "rzp_test_x", "RAZORPAY_KEY_SECRET": "s"}
    assert list(connectors_from_env(keys, ["a"])) == [REFUND] and connectors_from_env({}, ["a"]) == {}
    assert connectors_from_env(keys, ["a", "b"]) == {} and "2 tenants" in caplog.text

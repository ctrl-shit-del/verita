"""Dispute portals: the UDIR adapter against its mock server, and what a portal can and can't change on a case."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from conftest import NOW
from fastapi.testclient import TestClient

from sandbox import TENANT, build_world
from sandbox.simulated_model import SimulatedModel
from verita_disputes import (
    CaseStatus,
    Complaint,
    DisputeError,
    MockDisputePortal,
    Outcome,
    PortalStatus,
    Rail,
    UdirError,
    UdirPortal,
)
from verita_disputes.evidence import build_pack
from verita_disputes.udir_mock import MockUdir, build_app
from verita_gateway import GatewayError, NotSent, RequestState


def udir(**kw: Any) -> tuple[MockUdir, UdirPortal]:
    mock = MockUdir(clock=lambda: NOW, **kw)
    return mock, UdirPortal("http://testserver", mock.org_id, client=TestClient(build_app(mock)))  # type: ignore[arg-type]


def a_world(**kw: Any) -> tuple[Any, MockUdir]:
    mock, portal = udir(**kw)
    return build_world(SimulatedModel(), dispute_clock=lambda: NOW, portal=portal), mock


def open_case(w: Any, utr: str, rail: Rail = Rail.UPI_P2P) -> Any:
    return w.disputes.intake(Complaint(channel="app", reference=f"a-{utr}", customer_id="cust_asha"), utr=utr, rail=rail)


# ---- the interface ---------------------------------------------------------------------------
@pytest.mark.parametrize("which", ["udir", "mock"])
def test_raise_status_respond_close(which: str) -> None:
    portal: Any = udir()[1] if which == "udir" else MockDisputePortal(clock=lambda: NOW)
    p = portal.raise_complaint(utr="U1", rail="upi_p2p", amount_paise=30000, reason="no credit", idempotency_key="k1")
    assert p.is_open and p.ours and p.utr == "U1" and p.amount_paise == 30000
    same = portal.raise_complaint(utr="U1", rail="upi_p2p", amount_paise=30000, reason="no credit", idempotency_key="k1")
    chased = portal.raise_complaint(utr="U1", rail="upi_p2p", amount_paise=30000, reason="?", idempotency_key="k2")
    assert same.reference == chased.reference == p.reference
    assert portal.find("k1", "U1").reference == p.reference and portal.find("nope", "U1") is None
    news, cursor = portal.list_updates()
    assert [x.reference for x in news] == [p.reference] and portal.list_updates(cursor) == ([], cursor)
    assert portal.respond(p.reference, text="more proof", idempotency_key="k3").status is PortalStatus.PENDING
    done = portal.close(p.reference, reason="settled", idempotency_key="k4")
    assert done.status is PortalStatus.CLOSED and portal.get_status(p.reference) == done
    assert portal.close(p.reference, reason="settled", idempotency_key="k4") == done
    assert [x.reference for x in portal.list_updates(cursor)[0]] == [p.reference]
    after = portal.raise_complaint(utr="U1", rail="upi_p2p", amount_paise=1, reason="again", idempotency_key="k5")
    assert after.reference != p.reference


def test_udir_reference_and_clock() -> None:
    mock, portal = udir(answer_within=timedelta(hours=6))
    p = portal.raise_complaint(utr="635912345678", rail="upi_p2m", amount_paise=None, reason="x", idempotency_key="k")
    assert 14 <= len(p.reference) <= 16 and p.reference.isalnum() and p.due == NOW + timedelta(hours=6)
    assert mock.complaints[p.reference]["reqAdjCode"] == "MERCHANT_NOT_RECEIVED_CONFIRMATION"
    mock.resolve(p.reference, "TRANSACTION_CREDIT_CONFIRMATION")
    assert portal.get_status(p.reference).resolution == "the receiver was credited"
    mock.complaints[p.reference]["status"] = "SOMETHING_NEW"
    assert portal.get_status(p.reference).status is PortalStatus.UNKNOWN and portal.get_status(p.reference).is_open


def test_udir_tells_not_sent_from_unknown() -> None:
    def portal(answer: Any) -> UdirPortal:
        def reply(_: httpx.Request) -> httpx.Response:
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, httpx.Response) else httpx.Response(answer)
        return UdirPortal("http://x", "O", client=httpx.Client(transport=httpx.MockTransport(reply)))

    def go(answer: Any) -> None:
        portal(answer).raise_complaint(utr="U1", rail="upi_p2p", amount_paise=1, reason="", idempotency_key="k")

    for nothing_sent in (httpx.ConnectError("x"), 400, 403, httpx.Response(200, json={"result": "FAILURE"})):
        with pytest.raises(NotSent):
            go(nothing_sent)
    for unclear in (httpx.ReadTimeout("x"), 500, 504, 408, 409, httpx.Response(200, text="<xml/>"),
                    httpx.Response(200, json={"result": "SUCCESS"}), httpx.Response(200, json={"result": "?"})):
        with pytest.raises(UdirError):
            go(unclear)
    with pytest.raises(NotSent, match="only takes UPI"):
        udir()[1].raise_complaint(utr="U", rail="atm", amount_paise=1, reason="", idempotency_key="k")


# ---- on a case -------------------------------------------------------------------------------
def test_a_case_is_raised_followed_and_picked_up_again_when_it_closes() -> None:
    w, mock = a_world()
    svc = w.disputes
    case = svc.submit(open_case(w, "UTR1004").case_id)  # pending on the last day
    assert case.status is CaseStatus.WAITING_ON_PARTNER and case.partner_reference in mock.complaints
    assert w.gateway.get(TENANT, case.request_id).request.action == "raise_partner_dispute"
    assert [p.reference for p in case.portal_cases] == [case.partner_reference]
    assert svc.poll_portal() and svc.poll_portal() == []
    mock.resolve(case.partner_reference, "DEBIT_REVERSAL_CONFIRMATION")
    assert svc.check_portal(case.case_id).status is CaseStatus.RECOMMENDED
    case = svc.get(case.case_id)
    assert case.portal_cases[0].resolution == "the debit was reversed"
    assert case.reconciliation.outcome is Outcome.PENDING and not w.dispute_ops.reversals  # its word moves no money
    assert build_pack(case, w.gateway, w.evidence)["portal_complaints"][0]["status"] == "closed"


def test_a_lost_answer_waits_for_a_person_and_is_never_raised_twice() -> None:
    w, mock = a_world(fail_after=1)
    svc = w.disputes
    case = svc.submit(open_case(w, "UTR1004").case_id)
    rid = case.request_id
    assert case.status is CaseStatus.ESCALATED and w.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION
    assert len(mock.complaints) == 1
    assert svc.submit(case.case_id).request_id == rid and len(mock.complaints) == 1
    crn = next(iter(mock.complaints))
    check = w.gateway.check_provider(TENANT, rid, by="neha@acme")
    assert check.found and check.reference == crn
    with pytest.raises(GatewayError, match="did happen"):
        w.gateway.reconcile(TENANT, rid, happened=False, reviewer="neha@acme", reason="not on my screen")
    w.gateway.reconcile(TENANT, rid, happened=True, reviewer="neha@acme", reason="found it", reference=crn)
    assert svc.after_reconcile(rid, happened=True, by="neha@acme")
    case = svc.get(case.case_id)
    assert case.status is CaseStatus.WAITING_ON_PARTNER and case.partner_reference == crn


def test_a_portal_that_was_never_reached_is_a_plain_failure() -> None:
    w, mock = a_world()
    mock.org_id = "SOMEONE"  # refused
    case = w.disputes.submit(open_case(w, "UTR1004").case_id)
    assert w.gateway.get(TENANT, case.request_id).state is RequestState.FAILED and not mock.complaints


def test_inbound_complaints_join_the_case_by_utr_or_rrn() -> None:
    w, mock = a_world()
    svc = w.disputes
    case = open_case(w, "UTR1002")
    rrn = next(r.rrn for r in svc.sources.for_reference("UTR1002") if r.rrn)
    mock.receive(rrn.lower())
    mock.receive("UTR1002")
    mock.receive("UTR1008")
    mock.receive("UTR9999", rail="carrier-pigeon")
    svc.poll_portal()
    cases = svc.store.cases(TENANT)
    joined = svc.get(case.case_id)
    assert len(cases) == 2 and [c.channel for c in joined.complaints] == ["app", "udir", "udir"]
    assert len(joined.portal_cases) == 2 and not joined.portal_cases[0].ours and joined.rrn == rrn
    svc._portal_cursor = ""  # a restart reads everything again
    svc.poll_portal()
    assert svc.get(case.case_id).complaints == joined.complaints


def test_a_number_shared_by_several_payments_joins_none_of_them() -> None:
    w, _ = a_world()
    head = b"utr,rrn,amount,status,updated_at\n"
    w.disputes.sources.load("g.csv", head + b"UTR1001,10000000000000,1500.00,FAILED,\n"
                                            b"UTR1002,10000000000000,2000.00,SUCCESS,")
    a, b = open_case(w, "UTR1001"), open_case(w, "UTR1002")
    assert a.case_id != b.case_id and "10000000000000" not in {a.rrn, b.rrn}


def test_the_stricter_deadline_wins_and_compensation_stays_with_the_regulation() -> None:
    w, mock = a_world()
    svc = w.disputes
    case = open_case(w, "UTR1009", Rail.UPI_P2M)
    regulation = case.deadline
    assert regulation.days_left > 0
    crn = mock.receive("UTR1009", within=timedelta(hours=3))  # today
    svc.poll_portal()
    d = svc.get(case.case_id).deadline
    assert d.portal_due == date(2026, 12, 25) and d.days_left == 0
    assert (d.due, d.rule_id, d.compensation_due, d.days_late) == (
        regulation.due, regulation.rule_id, regulation.compensation_due, regulation.days_late)
    mock.complaints[crn]["responseDueBy"] = (NOW + timedelta(days=30)).isoformat()  # a looser one changes nothing
    d = svc.check_portal(case.case_id).deadline
    assert d.days_left == regulation.days_left and d.portal_due == date(2027, 1, 24)
    mock.resolve(crn, "RETURN")
    assert svc.check_portal(case.case_id).deadline == regulation


def test_a_payment_without_a_rule_still_gets_the_portals_deadline() -> None:
    w, mock = a_world()
    mock.receive("635900000001")  # nothing in our files, so no transaction date
    w.disputes.poll_portal()
    case = w.disputes.store.by_utr(TENANT, "635900000001")
    assert case.deadline.rule_id == "PORTAL" and case.deadline.compensation_due == 0


def test_answering_takes_two_people_and_runs_once() -> None:
    w, mock = a_world()
    svc = w.disputes
    case = open_case(w, "UTR1002")
    crn = mock.receive("UTR1002")
    svc.poll_portal()
    with pytest.raises(DisputeError):
        svc.answer_portal(case.case_id, "UPI000000009999", text="hello there", by="maya@acme")
    rid = svc.answer_portal(case.case_id, crn, text="Credited on 25 Dec, settlement line 3", by="maya@acme")
    assert mock.complaints[crn]["status"] == "OPEN"
    with pytest.raises(GatewayError, match="someone else"):
        w.gateway.approve(TENANT, rid, approver="maya@acme", reason="mine")
    token = w.gateway.approve(TENANT, rid, approver="neha@acme", reason="checked")
    assert svc.after_review(rid, approved=True, token=token, by="neha@acme", reason="checked")
    assert mock.complaints[crn]["status"] == "PENDING" and "Credited on 25 Dec" in mock.complaints[crn]["remarks"][-1]
    assert svc.get(case.case_id).portal_cases[0].status is PortalStatus.PENDING
    theirs = svc.answer_portal(case.case_id, crn, text="we withdraw it", by="maya@acme", close=True)
    assert w.gateway.get(TENANT, theirs).state is RequestState.ESCALATED  # it isn't ours to withdraw


def test_withdrawing_our_own_complaint() -> None:
    w, mock = a_world()
    svc = w.disputes
    case = svc.submit(open_case(w, "UTR1004").case_id)
    rid = svc.answer_portal(case.case_id, case.partner_reference, text="settled", by="maya@acme", close=True)
    token = w.gateway.approve(TENANT, rid, approver="neha@acme", reason="ok")
    svc.after_review(rid, approved=True, token=token, by="neha@acme", reason="ok")
    assert mock.complaints[case.partner_reference]["status"] == "CLOSED"
    assert svc.get(case.case_id).status is CaseStatus.RECOMMENDED


def test_a_portal_outage_loses_nothing() -> None:
    w, mock = a_world()
    mock.receive("UTR1002")
    mock.down = True
    with pytest.raises(UdirError):
        w.disputes.poll_portal()
    mock.down = False
    assert len(w.disputes.poll_portal()) == 1


def test_compensation_approved_in_the_queue_is_paid() -> None:
    """Regression: the approval was recorded, but nothing ran."""
    at = [NOW]
    w = build_world(SimulatedModel(), dispute_clock=lambda: at[0], dispute_role="beneficiary_bank")
    case = w.disputes.submit(open_case(w, "UTR1011").case_id)
    at[0] = NOW + timedelta(days=60)  # over 30 days late, so a person looks before it is paid
    w.disputes.decide(case.case_id, by="neha@acme", accept=True, reason="settlement shows R")
    held = next(r for r in w.gateway.list_requests(TENANT, {RequestState.AWAITING_APPROVAL})
                if r.request.action == "pay_compensation")
    rid = held.request.request_id
    token = w.gateway.approve(TENANT, rid, approver="neha@acme", reason="late because of the partner")
    assert w.disputes.after_review(rid, approved=True, token=token, by="neha@acme", reason="ok")
    assert w.gateway.get(TENANT, rid).state is RequestState.EXECUTED and len(w.dispute_ops.credits) == 1

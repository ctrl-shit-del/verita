"""Workspace: dispute cases, evidence packs and earned autonomy."""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from sandbox import TENANT
from sandbox.disputes_data import synthetic_cases
from sandbox.stack import Stack, build_stack
from verita_disputes import CaseStatus, Complaint, Rail

WS = "/workspace"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def login(st: Stack, key: str) -> TestClient:
    c = TestClient(st.app)
    c.post(f"{WS}/login", data={"key": key}, follow_redirects=False)
    return c


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]


def open_case(st: Stack, utr: str) -> str:
    return st.world.disputes.intake(Complaint(channel="whatsapp", reference=utr, customer_id="cust_asha"),
                                    utr=utr, rail=Rail.UPI_P2P).case_id


@pytest.fixture
def st() -> Stack:
    return build_stack(dispute_clock=lambda: NOW, autonomy_samples=10)


def test_case_list_is_sorted_by_deadline_with_compensation(st: Stack) -> None:
    for utr in ("UTR1001", "UTR1011", "UTR1002"):
        open_case(st, utr)
    page = login(st, "rev-maya-dev").get(f"{WS}/cases").text
    assert page.index("UTR1011") < page.index("UTR1001")  # the late one first
    assert "4d late · ₹400" in page and "₹400" in page and "due today" in page


def test_case_page_shows_matrix_clock_citation_and_lets_a_person_decide(st: Stack) -> None:
    cid = open_case(st, "UTR1001")
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/cases/{cid}").text
    assert "settlement_day.csv#" in page and "RC-5" in page and "DPCP-UPI-P2P" in page and "Due today" in page
    r = c.post(f"{WS}/cases/{cid}/submit", data={"csrf": csrf(page)})
    assert "Agree and run" in r.text
    r = c.post(f"{WS}/cases/{cid}/decide", data={"csrf": csrf(r.text), "verdict": "accept",
                                                 "reason": "settlement shows R"})
    assert r.status_code == 200 and "shadow-mode sample" in r.text
    assert st.world.disputes.get(cid).status is CaseStatus.RESOLVED and len(st.world.dispute_ops.reversals) == 1


def test_general_queue_approval_also_completes_the_case(st: Stack) -> None:
    cid = open_case(st, "UTR1001")
    case = st.world.disputes.submit(cid)
    c = login(st, "adm-ravi-dev")
    page = c.get(f"{WS}/requests/{case.request_id}").text
    c.post(f"{WS}/requests/{case.request_id}/approve", data={"csrf": csrf(page), "code": "verified_records"})
    assert st.world.disputes.get(cid).status is CaseStatus.RESOLVED
    assert st.world.disputes.store.shadow(TENANT)[0].decided_by == "ravi@acme"


def test_evidence_pack_downloads(st: Stack) -> None:
    cid = open_case(st, "UTR1001")
    c = login(st, "rev-maya-dev")
    pdf = c.get(f"{WS}/cases/{cid}/evidence.pdf")
    assert pdf.status_code == 200 and pdf.content[:5] == b"%PDF-"
    js = c.get(f"{WS}/cases/{cid}/evidence.json").json()
    assert js["reconciliation"]["rule"] == "RC-5" and len(js["pack_sha256"]) == 64


def test_autonomy_page_promotion_and_two_person_publish(st: Stack) -> None:
    utrs = synthetic_cases(st.world.disputes.sources, 10, base=date(2026, 12, 24), start=7000)
    for i, utr in enumerate(utrs):
        case = st.world.disputes.submit(open_case(st, utr))
        st.world.disputes.decide(case.case_id, by=("maya@acme", "neha@acme")[i % 2], accept=True, reason="R")
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/autonomy").text
    assert "100.0%" in page and "Propose autonomy" in page
    key = re.search(r'name="key" value="([^"]+)"', page).group(1)  # type: ignore[union-attr]
    r = ravi.post(f"{WS}/autonomy/propose", data={"csrf": csrf(page), "key": key})
    assert "Autonomy proposal saved" in r.text and re.search(r"<span>10</span>looser", r.text)
    pid = re.search(r"/proposals/(pp_[a-z0-9_]+)", str(r.url)).group(1)  # type: ignore[union-attr]
    npage = neha.get(f"{WS}/proposals/{pid}").text
    neha.post(f"{WS}/proposals/{pid}/publish", data={"csrf": csrf(npage), "reason": "replay reviewed"})
    assert "DR-A-UPIP2P-BENE-500" in ravi.get(f"{WS}/autonomy").text
    new = synthetic_cases(st.world.disputes.sources, 1, base=date(2026, 12, 24), start=7100)[0]
    assert st.world.disputes.submit(open_case(st, new)).status is CaseStatus.RESOLVED


def test_reviewers_cannot_propose_autonomy(st: Stack) -> None:
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/autonomy").text
    assert c.post(f"{WS}/autonomy/propose", data={"csrf": csrf(page), "key": "x"}).status_code == 403


def test_ineligible_slice_cannot_be_promoted_by_posting_its_key(st: Stack) -> None:
    case = st.world.disputes.submit(open_case(st, "UTR1001"))
    st.world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="R")
    c = login(st, "adm-ravi-dev")
    page = c.get(f"{WS}/autonomy").text
    key = "reverse_payment|upi_p2p|beneficiary_not_credited|501-2,000"
    r = c.post(f"{WS}/autonomy/propose", data={"csrf": csrf(page), "key": key})
    assert r.status_code == 400 and "more shadow decisions" in r.text

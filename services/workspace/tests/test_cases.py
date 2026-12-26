"""Workspace: dispute cases, evidence packs and earned autonomy."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from sandbox import TENANT
from sandbox.disputes_data import synthetic_cases
from sandbox.stack import WORKSPACE_KEYS, Stack, build_stack
from verita_api import ApiKey, Settings, create_app, hash_key
from verita_disputes import AuditConfig, CaseStatus, Complaint, Rail
from verita_gateway.mcp_proxy import GovernedToolProxy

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


def test_unreadable_rows_are_shown_on_the_case_and_the_list(st: Stack) -> None:
    st.world.disputes.sources.load("late.csv", b"utr,rrn,amount,credit_status,settlement_date\n"
                                               b"UTR1001,,1500.00,<b>?</b>,\n")
    cid = open_case(st, "UTR1001")
    c = login(st, "rev-maya-dev")
    page = c.get(f"{WS}/cases/{cid}").text
    assert "couldn&#39;t be read" in page or "couldn't be read" in page
    assert "late.csv#2" in page and "&lt;b&gt;?" in page and "<b>?" not in page and "RC-10" in page
    assert "late.csv#2" in c.get(f"{WS}/cases").text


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


# ---- after autonomy ------------------------------------------------------------------------------
@pytest.fixture
def running() -> Stack:
    """A stack where ravi proposed and neha published autonomy, and one automatic case waits for review."""
    st = build_stack(dispute_clock=lambda: NOW, autonomy_samples=10, audit=AuditConfig(share=1.0))
    for i, utr in enumerate(synthetic_cases(st.world.disputes.sources, 10, base=date(2026, 12, 24), start=7000)):
        case = st.world.disputes.submit(open_case(st, utr))
        st.world.disputes.decide(case.case_id, by=("maya@acme", "neha@acme")[i % 2], accept=True, reason="R")
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/autonomy").text
    key = re.search(r'name="key" value="([^"]+)"', page).group(1)  # type: ignore[union-attr]
    r = ravi.post(f"{WS}/autonomy/propose", data={"csrf": csrf(page), "key": key})
    publish(neha, str(r.url))
    new = synthetic_cases(st.world.disputes.sources, 1, base=date(2026, 12, 24), start=7100)[0]
    assert st.world.disputes.submit(open_case(st, new)).status is CaseStatus.RESOLVED
    return st


def publish(c: TestClient, url: str) -> str:
    page = c.get(url).text
    return c.post(url.split("?")[0] + "/publish", data={"csrf": csrf(page), "reason": "replay reviewed"}).text


def test_costly_error_after_promotion_leads_to_a_two_person_withdrawal(running: Stack) -> None:
    maya, ravi = login(running, "rev-maya-dev"), login(running, "adm-ravi-dev")
    page = maya.get(f"{WS}/autonomy/review").text
    action = re.search(r'action="(/workspace/autonomy/review/[^"]+)"', page).group(1)  # type: ignore[union-attr]
    assert "Post-autonomy review (1)" in maya.get(f"{WS}/autonomy").text
    r = maya.post(action, data={"csrf": csrf(page), "verdict": "disagree", "alternative": "reject_dispute",
                                "reason": "the bank confirmed the credit"})
    assert r.status_code == 200 and "Review saved" in r.text and "Nothing is waiting" in r.text
    page = ravi.get(f"{WS}/autonomy").text
    assert 'class="flash err" role="alert"' in page and "1 costly error(s) found after promotion" in page
    assert "still running automatically" in page and "After autonomy" in page and "Before autonomy" in page
    assert running.world.gateway.policy(TENANT, "reverse_payment").policy.version == "1.2"  # nothing published itself
    url = re.search(r'href="(/workspace/proposals/pp_[^"]+)"', page).group(1)  # type: ignore[union-attr]
    proposal = running.workspace.state.proposals.get(TENANT, url.split("/")[-1])
    assert proposal.proposer == "maya@acme" and proposal.replay.total > 0 and "automatically" in proposal.note
    publish(ravi, url)
    assert running.world.gateway.policy(TENANT, "reverse_payment").policy.version == "1.3"
    page = ravi.get(f"{WS}/autonomy").text
    assert 'role="alert"' not in page and "Propose autonomy<" not in page  # the slice has to earn it again
    again = synthetic_cases(running.world.disputes.sources, 1, base=date(2026, 12, 24), start=7200)[0]
    assert running.world.disputes.submit(open_case(running, again)).status is CaseStatus.AWAITING_DECISION


def test_promotion_approver_cannot_review_through_the_page(running: Stack) -> None:
    neha = login(running, "adm-neha-dev")
    page = neha.get(f"{WS}/autonomy/review").text
    assert "someone else has to review" in page and 'name="verdict"' not in page
    rid = running.world.disputes.audit.queue()[0].request_id
    r = neha.post(f"{WS}/autonomy/review/{rid}", data={"csrf": csrf(page), "verdict": "agree", "reason": "fine"})
    assert r.status_code == 400 and len(running.world.disputes.audit.queue()) == 1
    assert neha.post(f"{WS}/autonomy/review/{rid}", data={"csrf": "x", "verdict": "agree"}).status_code == 403


def test_a_second_costly_review_reuses_the_open_proposal(running: Stack) -> None:
    for utr in synthetic_cases(running.world.disputes.sources, 1, base=date(2026, 12, 24), start=7300):
        running.world.disputes.submit(open_case(running, utr))
    from verita_disputes import Action

    for s in running.world.disputes.audit.queue():
        running.world.disputes.audit.review(s.request_id, by="maya@acme", agree=False, alternative=Action.REJECT,
                                            reason="credited")
    book = running.workspace.state.proposals
    assert len([p for p in book.for_tenant(TENANT) if p.status == "open"]) == 1


# ---- approval limits -------------------------------------------------------------------------
def reversal(st: Stack, rupees: str) -> tuple[str, str]:
    utr = synthetic_cases(st.world.disputes.sources, 1, base=date(2026, 12, 24), start=8000, amount=rupees)[0]
    case = st.world.disputes.submit(open_case(st, utr))
    assert case.status is CaseStatus.AWAITING_DECISION
    return case.case_id, case.request_id


def agree(c: TestClient, page: str, cid: str, rid: str) -> tuple[str, int, str]:
    """Approve from the case page or the queue, whether or not the page offers it. Returns the page before."""
    if page == "case":
        url, action = f"{WS}/cases/{cid}", "decide"
        data = {"verdict": "accept", "reason": "settlement shows R"}
    else:
        url, action, data = f"{WS}/requests/{rid}", "approve", {"code": "verified_records"}
    before = c.get(url).text
    r = c.post(f"{url}/{action}", data={"csrf": csrf(before), **data})
    return before, r.status_code, r.text


@pytest.mark.parametrize("page", ["case", "queue"])
def test_limit_applies_to_a_large_reversal_on_both_pages(st: Stack, page: str) -> None:
    cid, rid = reversal(st, "40000.00")
    maya = login(st, "rev-maya-dev")  # limit 15,000
    assert "40,000" in maya.get(f"{WS}/queue").text
    before, status, after = agree(maya, page, cid, rid)
    assert "Above your approval limit" in before and "and run" not in before
    assert status == 400 and "Above your approval limit" in after
    assert st.world.dispute_ops.reversals == {} and st.world.disputes.store.shadow(TENANT) == []
    assert agree(login(st, "adm-neha-dev"), page, cid, rid)[1] == 200  # no limit
    assert len(st.world.dispute_ops.reversals) == 1


@pytest.mark.parametrize("page", ["case", "queue"])
def test_limit_lets_a_small_reversal_through_on_both_pages(st: Stack, page: str) -> None:
    cid, rid = reversal(st, "400.00")
    before, status, _ = agree(login(st, "rev-maya-dev"), page, cid, rid)
    assert "and run" in before and status == 200 and len(st.world.dispute_ops.reversals) == 1


@pytest.mark.parametrize("page", ["case", "queue"])
def test_unreadable_amount_needs_someone_without_a_limit(st: Stack, page: str) -> None:
    cid, rid = reversal(st, "400.00")
    action = st.world.gateway.policy(TENANT, "reverse_payment").policy.action
    object.__setattr__(action, "amount_arg", None)  # a policy published before amounts were declared
    before, status, _ = agree(login(st, "rev-maya-dev"), page, cid, rid)
    assert "amount can&#39;t be read" in before and status == 400 and st.world.dispute_ops.reversals == {}
    assert agree(login(st, "adm-neha-dev"), page, cid, rid)[1] == 200


def test_a_reviewer_over_their_limit_can_still_override(st: Stack) -> None:
    cid, _ = reversal(st, "40000.00")
    maya = login(st, "rev-maya-dev")
    page = maya.get(f"{WS}/cases/{cid}").text
    maya.post(f"{WS}/cases/{cid}/decide", data={"csrf": csrf(page), "verdict": "override", "alternative": "escalate_to_team",
                                                "reason": "needs a closer look"})
    assert st.world.disputes.get(cid).status is CaseStatus.ESCALATED and st.world.dispute_ops.reversals == {}


@pytest.mark.parametrize(("rupees", "closed_by_one"), [("40000.00", False), ("400.00", True)])
def test_second_reviewer_rule_uses_the_reversal_amount(st: Stack, rupees: str, closed_by_one: bool) -> None:
    from verita_gateway import RequestState

    cid, rid = reversal(st, rupees)
    ops, real = st.world.dispute_ops, st.world.dispute_ops.reverse

    def lost(**kw: object) -> str:
        raise TimeoutError

    ops.reverse = lost
    neha = login(st, "adm-neha-dev")
    agree(neha, "case", cid, rid)
    ops.reverse = real
    page = neha.get(f"{WS}/requests/{rid}").text
    neha.post(f"{WS}/requests/{rid}/reconcile", data={"csrf": csrf(page), "outcome": "did_not_happen",
                                                      "code": "statement"})
    state = st.world.gateway.get(TENANT, rid).state
    assert state is (RequestState.FAILED if closed_by_one else RequestState.NEEDS_RECONCILIATION)


class Downstream:
    def __init__(self, st: Stack) -> None:
        self.ops = st.world.dispute_ops

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = arguments or {}
        ref = self.ops.reverse(utr=args["utr"], amount_paise=args["amount_paise"], idempotency_key=args["utr"])
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=ref)], is_error=False)


def approve_by(st: Stack, route: str, key: str, case_id: str, rid: str) -> bool:
    """Approve and run a reversal as the holder of `key`. False when the approval is refused."""
    if route == "workspace":
        return agree(login(st, key), "case", case_id, rid)[1] == 200
    keys = {hash_key(k): ApiKey(TENANT, who, frozenset(scopes)) for k, (who, scopes) in WORKSPACE_KEYS.items()}
    api = TestClient(create_app(Settings(gateway=st.world.gateway, evidence=st.world.evidence, api_keys=keys)))
    r = api.post(f"/v1/requests/{rid}/approve", headers={"Authorization": f"Bearer {key}"}, json={"reason": "R seen"})
    if r.status_code != 200:
        assert r.status_code == 403 and r.json()["error"] == "ApprovalRefused"
        assert "Above your approval limit" in r.json()["detail"] and "token" not in r.json()
        return False
    if route == "api":
        done = api.post("/v1/executions", headers={"Authorization": "Bearer agent-dev", "Idempotency-Key": rid},
                        json={"request_id": rid, "token": r.json()["token"]})
        return bool(done.json()["state"] == "executed")
    proxy = GovernedToolProxy(st.world.gateway, TENANT, Downstream(st))
    return asyncio.run(proxy.resume(rid, r.json()["token"])).status == "executed"


def waiting_reversal(st: Stack, route: str, rupees: str) -> tuple[str, str]:
    if route != "mcp":
        return reversal(st, rupees)
    utr = synthetic_cases(st.world.disputes.sources, 1, base=date(2026, 12, 24), start=8000, amount=rupees)[0]
    cid = open_case(st, utr)
    res = asyncio.run(GovernedToolProxy(st.world.gateway, TENANT, Downstream(st)).call(
        "reverse_payment", {"case_id": cid, "utr": utr, "rail": "upi_p2p", "amount_paise": int(float(rupees) * 100)}))
    assert res.status == "awaiting_approval" and res.request_id
    return cid, res.request_id


@pytest.mark.parametrize("route", ["api", "mcp", "workspace"])
@pytest.mark.parametrize(("key", "rupees", "allowed"), [
    ("rev-maya-dev", "40000.00", False), ("rev-maya-dev", "400.00", True),
    ("adm-neha-dev", "40000.00", True), ("adm-neha-dev", "400.00", True)])
def test_limits_hold_on_every_route(st: Stack, route: str, key: str, rupees: str, allowed: bool) -> None:
    cid, rid = waiting_reversal(st, route, rupees)
    assert approve_by(st, route, key, cid, rid) is allowed
    assert len(st.world.dispute_ops.reversals) == int(allowed)
    refusals = [r for r in st.world.evidence.records(TENANT) if r.kind == "approval_refused"]
    assert len(refusals) == int(not allowed)


def test_the_dispute_portal_on_the_case_page() -> None:
    from datetime import timedelta

    from verita_disputes import UdirPortal
    from verita_disputes.udir_mock import MockUdir, build_app

    udir = MockUdir()
    portal = UdirPortal("http://testserver", udir.org_id, client=TestClient(build_app(udir)))
    st = build_stack(portal=portal)
    cid = open_case(st, "UTR1002")
    crn = udir.receive("UTR1002", within=timedelta(minutes=1))
    maya, neha = login(st, "rev-maya-dev"), login(st, "adm-neha-dev")

    def post(c: TestClient, path: str, page: str, **data: str) -> str:
        return c.post(f"{WS}{path}", data={"csrf": csrf(c.get(f"{WS}{page}").text), **data}).text

    assert "portal was read" in post(maya, "/portal/poll", "/cases")
    page = maya.get(f"{WS}/cases/{cid}").text
    assert crn in page and "another bank" in page and "Portal wants an answer by" in page
    assert "Withdraw it" not in page  # it isn't ours
    held = post(maya, f"/cases/{cid}/portal", f"/cases/{cid}", step="respond", reference=crn, text="Credited: line 3")
    assert "Someone else has to confirm" in held and udir.complaints[crn]["status"] == "OPEN"
    rid = next(r.request.request_id for r in st.world.gateway.list_requests(TENANT)
               if r.request.action == "respond_partner_dispute")
    post(neha, f"/requests/{rid}/approve", f"/requests/{rid}", code="documents_checked")
    assert udir.complaints[crn]["status"] == "PENDING"
    udir.down = True
    assert "The portal didn&#39;t answer" in post(maya, f"/cases/{cid}/portal", f"/cases/{cid}", step="check")
    assert "didn&#39;t answer" in post(maya, "/portal/poll", "/cases")


def test_messages_to_the_customer_show_on_the_case() -> None:
    st = build_stack()
    svc = st.world.disputes
    cid = svc.intake(Complaint(channel="email", reference="m1", customer_id="cust_asha"), utr="UTR1001",
                     rail=Rail.UPI_P2P).case_id
    svc.submit(cid)
    svc.decide(cid, by="neha@acme", accept=True, reason="ok")
    real = st.service.outboxes["email"].deliver
    st.service.outboxes["email"].deliver = lambda *a, **kw: (_ for _ in ()).throw(TimeoutError())  # type: ignore[method-assign]
    svc.notices.run_once()
    st.service.outboxes["email"].deliver = real  # type: ignore[method-assign]
    maya = login(st, "rev-maya-dev")
    page = maya.get(f"{WS}/cases/{cid}").text
    assert "may not have arrived" in page and "Send again" in page
    data = {"csrf": csrf(page), "notice": svc.notices.for_case(cid)[0].id}
    assert "sent again shortly" in maya.post(f"{WS}/cases/{cid}/send-again", data=data).text
    assert svc.notices.run_once() >= 1 and "sent " in maya.get(f"{WS}/cases/{cid}").text
    assert "can&#39;t be sent again" in maya.post(f"{WS}/cases/{cid}/send-again", data=data).text


def test_the_case_page_says_whose_deadline_it_is_and_flags_a_late_credit(st: Stack) -> None:
    late, theirs = open_case(st, "UTR1001"), open_case(st, "UTR1011")
    st.world.disputes.clock = lambda: NOW + timedelta(days=2)
    st.world.disputes.refresh_all()
    client = login(st, "rev-maya-dev")
    page = client.get(f"{WS}/cases/{late}").text
    assert "Breach: 2 days late" in page and "para 4.6" in page and "we are the originator bank" in page
    page = client.get(f"{WS}/cases/{theirs}").text
    assert "Deadline of the beneficiary bank" in page and "they owe ₹600 now" in page and "4.4(a)" in page
    listed = client.get(f"{WS}/cases").text
    assert "credit the customer: 2d late" in listed and "<span>₹0</span>compensation we owe so far" in listed


def test_a_payment_reversed_in_time_does_not_look_overdue(st: Stack) -> None:
    """Regression: with no portal complaint at all, it said that the portal's deadline had passed."""
    cid, client = open_case(st, "UTR1003"), login(st, "rev-maya-dev")  # reversed the day it was paid, due yesterday
    st.world.disputes.clock = lambda: NOW + timedelta(days=1)
    st.world.disputes.refresh_all()
    for url in (f"{WS}/cases", f"{WS}/cases/{cid}"):
        page = client.get(url).text.lower()
        assert "settled in time" in page and "portal deadline passed" not in page

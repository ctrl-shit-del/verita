"""The workspace end to end: sign-in, approvals that reach the customer, the policy sandbox, the kill switch."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sandbox import ROOT, TENANT
from sandbox.stack import Stack, build_stack
from verita_channels.conversation import REVIEW_DECLINED
from verita_gateway import DecisionRequest, RequestState, verify_chain

ASHA = "919876500001"
WS = "/workspace"
REFUND_POLICY = (Path(ROOT) / "policies" / "fintech" / "refund_payment.yaml").read_text()


def wa(st: Stack, text: str) -> None:
    body, sig = st.whatsapp.inbound(ASHA, text=text)
    assert st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200


def login(st: Stack, key: str) -> TestClient:
    c = TestClient(st.app)
    r = c.post(f"{WS}/login", data={"key": key}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def csrf(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf token on page"
    return m.group(1)


def approval_request(st: Stack) -> str:
    wa(st, "please refund my prepayment of 20000")
    waiting = st.world.gateway.list_requests(TENANT, {RequestState.AWAITING_APPROVAL})
    assert len(waiting) == 1
    return waiting[0].request.request_id


@pytest.fixture
def st() -> Stack:
    return build_stack(assistant_money=True)


# ---- sign in ---------------------------------------------------------------------------
def test_signed_out_users_are_sent_to_login(st: Stack) -> None:
    r = TestClient(st.app).get(f"{WS}/queue", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"{WS}/login"


@pytest.mark.parametrize("key", ["agent-dev", "nope", ""])
def test_agent_and_unknown_keys_cannot_sign_in(st: Stack, key: str) -> None:
    r = TestClient(st.app).post(f"{WS}/login", data={"key": key}, follow_redirects=False)
    assert r.status_code in {401, 422} and "verita_ws" not in r.cookies


def test_tampered_session_cookie_is_refused(st: Stack) -> None:
    c = login(st, "rev-maya-dev")
    value = c.cookies.get("verita_ws")
    c.cookies.clear()
    c.cookies.set("verita_ws", value[:-2] + ("A" if value[-1] != "A" else "B") + value[-1], path=WS)
    assert c.get(f"{WS}/queue", follow_redirects=False).status_code == 303


def test_pages_send_security_headers(st: Stack) -> None:
    r = login(st, "rev-maya-dev").get(f"{WS}/queue")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


# ---- approvals -------------------------------------------------------------------------
def test_queue_shows_the_case_with_its_clause_and_facts(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "rev-maya-dev")
    q = c.get(f"{WS}/queue").text
    assert rid in q and "RF-6" in q and "20,000" in q
    d = c.get(f"{WS}/requests/{rid}").text
    assert "history.payment_amount" in d and "25,000" in d and "profile.standing" in d
    assert "Gateway decided" in d and "args.amount &lt;= 10000" not in d  # matched clause shown, not the others


def test_reviewer_over_their_limit_cannot_approve(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "rev-maya-dev")  # limit 15,000
    page = c.get(f"{WS}/requests/{rid}").text
    assert "Above your approval limit" in page and "Approve and run" not in page
    r = c.post(f"{WS}/requests/{rid}/approve", data={"csrf": csrf(page), "code": "goodwill"})
    assert r.status_code == 400 and st.world.razorpay.refunds == {}


def test_approval_needs_a_reason_code(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "adm-ravi-dev")
    token = csrf(c.get(f"{WS}/requests/{rid}").text)
    assert c.post(f"{WS}/requests/{rid}/approve", data={"csrf": token}).status_code == 400
    r = c.post(f"{WS}/requests/{rid}/approve", data={"csrf": token, "code": "other", "note": " "})
    assert r.status_code == 400 and "Add a note" in r.text
    assert st.world.gateway.get(TENANT, rid).state is RequestState.AWAITING_APPROVAL


def test_approval_runs_the_action_and_tells_the_customer(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "adm-ravi-dev")
    token = csrf(c.get(f"{WS}/requests/{rid}").text)
    r = c.post(f"{WS}/requests/{rid}/approve", data={"csrf": token, "code": "documents_checked",
                                                      "note": "prepayment receipt matches"})
    assert r.status_code == 200 and "The action ran and the customer has been told" in r.text
    assert [x["amount"] for x in st.world.razorpay.refunds.values()] == [2_000_000]  # paise
    assert "our team approved your refund of Rs 20000" in st.whatsapp.texts_to(ASHA)[-1]
    rec = st.world.gateway.get(TENANT, rid)
    assert rec.state is RequestState.EXECUTED and rec.approver == "ravi@acme"
    assert "documents_checked" in (rec.approval_reason or "")
    assert verify_chain(st.world.evidence.records(TENANT), st.world.evidence.payloads(TENANT)).ok


def test_rejection_tells_the_customer_and_nothing_runs(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "rev-maya-dev")  # limits don't apply to rejecting
    token = csrf(c.get(f"{WS}/requests/{rid}").text)
    r = c.post(f"{WS}/requests/{rid}/reject", data={"csrf": token, "code": "needs_documents"})
    assert r.status_code == 200 and st.world.razorpay.refunds == {}
    assert st.whatsapp.texts_to(ASHA)[-1] == REVIEW_DECLINED
    assert st.world.gateway.get(TENANT, rid).state is RequestState.REJECTED


def test_forms_without_the_csrf_token_are_refused(st: Stack) -> None:
    rid = approval_request(st)
    c = login(st, "adm-ravi-dev")
    r = c.post(f"{WS}/requests/{rid}/approve", data={"csrf": "forged", "code": "goodwill"})
    assert r.status_code == 403 and st.world.razorpay.refunds == {}


# ---- policy sandbox --------------------------------------------------------------------
def loosened() -> str:
    return REFUND_POLICY.replace('version: "1.2"', 'version: "1.3"').replace(
        'when: "args.amount <= 10000"', 'when: "args.amount <= 25000"')


def test_reviewers_cannot_open_the_sandbox_or_controls(st: Stack) -> None:
    c = login(st, "rev-maya-dev")
    assert c.get(f"{WS}/policies/refund_payment/sandbox").status_code == 403
    assert c.get(f"{WS}/controls").status_code == 403


def test_replay_shows_which_past_decisions_would_loosen(st: Stack) -> None:
    rid = approval_request(st)
    wa(st, "please refund the late fee")  # tier 0 under both versions
    c = login(st, "adm-ravi-dev")
    page = c.get(f"{WS}/policies/refund_payment/sandbox").text
    assert "RF-6" in page  # the editor opens on the active source
    r = c.post(f"{WS}/policies/refund_payment/sandbox", data={"csrf": csrf(page), "text": loosened(),
                                                              "intent": "replay", "segment": "profile.standing"})
    assert r.status_code == 200
    assert re.search(r"<span>2</span>past decisions replayed", r.text)
    assert re.search(r"<span>1</span>looser", r.text) and rid in r.text
    assert st.world.gateway.policy(TENANT, "refund_payment").policy.version == "1.2"  # replay changes nothing


def test_two_person_publish(st: Stack) -> None:
    earlier = approval_request(st)
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/policies/refund_payment/sandbox").text
    r = ravi.post(f"{WS}/policies/refund_payment/sandbox", data={
        "csrf": csrf(page), "text": loosened(), "intent": "propose", "note": "raise self-service limit"})
    assert r.status_code == 200 and "A second admin must publish it" in r.text
    pid = re.search(r"/proposals/(pp_[a-z0-9_]+)", str(r.url)).group(1)  # type: ignore[union-attr]

    own = ravi.post(f"{WS}/proposals/{pid}/publish", data={"csrf": csrf(r.text), "reason": "ship"})
    assert own.status_code == 400 and "someone else" in own.text
    assert st.world.gateway.policy(TENANT, "refund_payment").policy.version == "1.2"

    npage = neha.get(f"{WS}/proposals/{pid}").text
    done = neha.post(f"{WS}/proposals/{pid}/publish", data={"csrf": csrf(npage), "reason": "replay reviewed"})
    assert done.status_code == 200 and "Published" in done.text
    assert st.world.gateway.policy(TENANT, "refund_payment").policy.version == "1.3"
    pub = [st.world.evidence.payloads(TENANT)[r.seq] for r in st.world.evidence.records(TENANT)
           if r.kind == "policy_published"]
    assert pub[0]["proposer"] == "ravi@acme" and pub[0]["approver"] == "neha@acme" and "looser" in pub[0]["replay"]

    st.world.gateway.reject(TENANT, earlier, approver="neha@acme", reason="asked again under the new policy")
    wa(st, "please refund my prepayment of 20000")  # new decisions use 1.2: verification, not approval
    assert st.world.gateway.list_requests(TENANT, {RequestState.AWAITING_STEP_UP})


def test_sandbox_rejects_bad_candidates(st: Stack) -> None:
    c = login(st, "adm-ravi-dev")
    token = csrf(c.get(f"{WS}/policies/refund_payment/sandbox").text)
    url = f"{WS}/policies/refund_payment/sandbox"
    same_version = c.post(url, data={"csrf": token, "text": REFUND_POLICY, "intent": "propose", "note": "x"})
    assert same_version.status_code == 400 and "bump the version" in same_version.text
    bad_yaml = c.post(url, data={"csrf": token, "text": "id: [unclosed", "intent": "replay"})
    assert bad_yaml.status_code == 400 and "invalid YAML" in bad_yaml.text
    unreachable = loosened().replace('when: "args.amount <= 0"', 'when: "true"')
    r = c.post(url, data={"csrf": token, "text": unreachable, "intent": "replay"})
    assert r.status_code == 400 and "Unreachable" in r.text
    no_note = c.post(url, data={"csrf": token, "text": loosened(), "intent": "propose", "note": ""})
    assert no_note.status_code == 400 and "why" in no_note.text


# ---- controls --------------------------------------------------------------------------
def test_kill_switch_stops_and_resumes_an_action(st: Stack) -> None:
    c = login(st, "adm-ravi-dev")
    token = csrf(c.get(f"{WS}/controls").text)
    r = c.post(f"{WS}/controls/kill", data={"csrf": token, "action": "refund_payment", "on": "1",
                                            "reason": "provider incident"})
    assert r.status_code == 200 and "Kill switch on" in r.text
    wa(st, "please refund the late fee")
    assert st.world.razorpay.refunds == {} and st.world.gateway.list_requests(TENANT, {RequestState.ESCALATED})
    assert "Kill switch on for: refund_payment" in c.get(f"{WS}/queue").text
    c.post(f"{WS}/controls/kill", data={"csrf": token, "action": "refund_payment", "on": "0", "reason": "fixed"})
    wa(st, "please refund the late fee")
    assert len(st.world.razorpay.refunds) == 1
    assert c.post(f"{WS}/controls/kill", data={"csrf": token, "action": "drop_tables", "on": "1",
                                               "reason": "x"}).status_code == 400


def test_evidence_page_verifies_the_chain(st: Stack) -> None:
    approval_request(st)
    page = login(st, "rev-maya-dev").get(f"{WS}/evidence").text
    assert "verified" in page and "Gateway decided" in page


# ---- Postgres ------------------------------------------------------------------------
def test_queue_and_approval_work_on_postgres() -> None:
    import os
    import uuid

    import psycopg

    from verita_channels.stores import migrate as migrate_channels
    from verita_ledger import migrate as migrate_ledger

    admin = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
    app_dsn = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")
    try:
        psycopg.connect(admin, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("no Postgres available")
    migrate_ledger(admin)
    migrate_channels(admin)
    tenant = f"t_{uuid.uuid4().hex[:8]}"
    st = build_stack(tenant=tenant, pg_dsn=app_dsn, assistant_money=True)
    wa(st, "please refund my prepayment of 20000")
    other_tenant = f"t_{uuid.uuid4().hex[:8]}"
    assert build_stack(tenant=other_tenant, pg_dsn=app_dsn, assistant_money=True).world.gateway.list_requests(other_tenant) == []
    restarted = build_stack(tenant=tenant, pg_dsn=app_dsn, reuse=st, assistant_money=True)  # reviewer acts after a server restart
    c = login(restarted, "adm-ravi-dev")
    rid = restarted.world.gateway.list_requests(tenant, {RequestState.AWAITING_APPROVAL})[0].request.request_id
    assert rid in c.get(f"{WS}/queue").text
    c.post(f"{WS}/requests/{rid}/approve", data={"csrf": csrf(c.get(f"{WS}/requests/{rid}").text),
                                                  "code": "documents_checked"})
    assert len(restarted.world.razorpay.refunds) == 1
    assert "our team approved" in restarted.whatsapp.texts_to(ASHA)[-1]


def _pg_dsns() -> tuple[str, str]:
    import os

    import psycopg

    from verita_channels.stores import migrate as migrate_channels
    from verita_ledger import migrate as migrate_ledger

    admin = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
    app_dsn = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")
    try:
        psycopg.connect(admin, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("no Postgres available")
    migrate_ledger(admin)
    migrate_channels(admin)
    return admin, app_dsn


def test_published_policy_kill_switch_and_proposals_survive_restart_and_reach_other_nodes() -> None:
    import uuid

    _, app_dsn = _pg_dsns()
    tenant = f"t_{uuid.uuid4().hex[:8]}"
    node_a = build_stack(tenant=tenant, pg_dsn=app_dsn, assistant_money=True)
    node_b = build_stack(tenant=tenant, pg_dsn=app_dsn, reuse=node_a, assistant_money=True)  # second instance, same database
    ravi, neha = login(node_a, "adm-ravi-dev"), login(node_b, "adm-neha-dev")
    page = ravi.get(f"{WS}/policies/refund_payment/sandbox").text
    r = ravi.post(f"{WS}/policies/refund_payment/sandbox", data={
        "csrf": csrf(page), "text": loosened(), "intent": "propose", "note": "raise self-service limit"})
    pid = re.search(r"/proposals/(pp_[a-z0-9_]+)", str(r.url)).group(1)  # type: ignore[union-attr]
    npage = neha.get(f"{WS}/proposals/{pid}")  # proposal written on node A, read on node B
    assert npage.status_code == 200
    neha.post(f"{WS}/proposals/{pid}/publish", data={"csrf": csrf(npage.text), "reason": "ok"})
    assert node_a.world.gateway.policy(tenant, "refund_payment").policy.version == "1.3"  # published on B
    node_b.world.gateway.kill(tenant, "refund_payment", by="neha@acme", reason="incident")
    assert node_a.world.gateway.killed(tenant) == {"refund_payment"}

    restarted = build_stack(tenant=tenant, pg_dsn=app_dsn, reuse=node_a, assistant_money=True)
    assert restarted.world.gateway.policy(tenant, "refund_payment").policy.version == "1.3"
    assert restarted.world.gateway.killed(tenant) == {"refund_payment"}
    assert "published" in login(restarted, "rev-maya-dev").get(f"{WS}/policies").text


def test_unreadable_governance_state_fails_closed(st: Stack) -> None:
    class Broken:
        def state(self, tenant_id: str) -> None:
            raise ConnectionError("db down")

    st.world.gateway._governance = Broken()  # type: ignore[assignment]
    wa(st, "please refund the late fee")
    assert st.world.razorpay.refunds == {}
    # whether the assistant may ask can't be read either, so it may not
    assert "assistant_refused" in [r.kind for r in st.world.evidence.records(TENANT)]


# ---- unknown outcomes ----------------------------------------------------------------------
def test_unknown_outcomes_are_listed_in_the_queue(st: Stack) -> None:
    rid = approval_request(st)

    class TimesOut:
        def execute(self, action: str, args: dict[str, object], idempotency_key: str) -> None:
            raise TimeoutError

    st.world.toolbox.connectors["refund_payment"] = TimesOut()  # type: ignore[assignment]
    neha = login(st, "adm-neha-dev")
    assert "Needs reconciliation" not in neha.get(f"{WS}/queue").text
    page = neha.get(f"{WS}/requests/{rid}").text
    neha.post(f"{WS}/requests/{rid}/approve", data={"csrf": csrf(page), "code": "verified_records", "note": "ok"})
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION
    queue = neha.get(f"{WS}/queue").text
    section = queue.split("Needs reconciliation")[1].split("</section>")[0]
    assert rid in section and "connector_error: TimeoutError" in section
    told = st.whatsapp.texts_to(ASHA)[-1]
    assert "can't confirm yet" in told and "initiated" not in told


def test_opening_the_queue_settles_requests_whose_server_died(st: Stack) -> None:
    from datetime import timedelta

    gw = st.world.gateway
    rid = approval_request(st)
    gw.approve(TENANT, rid, approver="neha@acme", reason="ok")
    gw._store.transition(TENANT, rid, {RequestState.AUTHORIZED}, RequestState.EXECUTING, idempotency_key=rid,
                         connector_called_at=gw.get(TENANT, rid).updated_at)
    c = login(st, "rev-maya-dev")
    assert "Needs reconciliation" not in c.get(f"{WS}/queue").text  # it may still be running
    gw._stall_after = timedelta(0)
    assert rid in c.get(f"{WS}/queue").text.split("Needs reconciliation")[1].split("</section>")[0]


# ---- closing an unknown outcome --------------------------------------------------------------
def lost_refund(st: Stack, happened: bool) -> str:
    """Ravi approves a refund whose answer is lost, after (or before) the provider made it."""
    rid = approval_request(st)
    conn = st.world.toolbox.connectors["refund_payment"]
    real = conn.inner.execute  # type: ignore[attr-defined]

    def lost(action: str, args: dict[str, object], key: str) -> None:
        if happened:
            real(action, args, key)
        raise TimeoutError

    conn.inner.execute = lost  # type: ignore[attr-defined]
    ravi = login(st, "adm-ravi-dev")
    act(ravi, rid, "approve", code="verified_records")
    conn.inner.execute = real  # type: ignore[attr-defined]
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION
    return rid


def act(c: TestClient, rid: str, what: str, **data: str) -> str:
    page = c.get(f"{WS}/requests/{rid}").text
    return str(c.post(f"{WS}/requests/{rid}/{what}", data={"csrf": csrf(page), **data}).text)


def test_reviewer_closes_an_unclear_refund_that_went_through(st: Stack) -> None:
    rid = lost_refund(st, True)
    neha = login(st, "adm-neha-dev")
    page = act(neha, rid, "check")
    ref = next(iter(st.world.razorpay.refunds))
    assert f'value="{ref}"' in page and 'value="happened" selected' in page
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION  # a person still confirms
    done = act(neha, rid, "reconcile", outcome="happened", reference=ref, code="provider_dashboard")
    assert "Outcome recorded" in done and "it happened" in done
    assert st.world.gateway.get(TENANT, rid).state is RequestState.EXECUTED
    assert "initiated" in st.whatsapp.texts_to(ASHA)[-1] and st.world.directory.data["cust_asha"]["refunds_30d"] == 1
    body, sig = st.world.razorpay.settle(ref)  # later provider updates reach the same conversation
    st.client.post("/v1/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
    assert "has been processed" in st.whatsapp.texts_to(ASHA)[-1]
    assert verify_chain(st.world.evidence.records(TENANT)).ok


def test_did_not_happen_above_the_limit_takes_two_people_then_can_be_asked_again(st: Stack) -> None:
    rid = lost_refund(st, False)  # 20,000; the lowest approval limit is 15,000
    neha, maya = login(st, "adm-neha-dev"), login(st, "rev-maya-dev")
    said = {"outcome": "did_not_happen", "code": "provider_dashboard"}
    assert "second person has to confirm" in act(neha, rid, "reconcile", **said)
    assert "a second person has to confirm it" in act(neha, rid, "reconcile", **said)
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION
    page = maya.get(f"{WS}/requests/{rid}").text
    assert "neha@acme recorded" in page and "You can't record" in page and 'value="did_not_happen"' not in page
    assert "Above your approval limit" in act(maya, rid, "reconcile", **said)  # her limit doesn't cover it
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION
    act(login(st, "adm-ravi-dev"), rid, "reconcile", **said)
    assert st.world.gateway.get(TENANT, rid).state is RequestState.FAILED
    assert "didn't go through" in st.whatsapp.texts_to(ASHA)[-1]
    assert approval_request(st) != rid


def test_closing_needs_an_outcome_a_reason_and_csrf(st: Stack) -> None:
    rid = lost_refund(st, True)
    neha = login(st, "adm-neha-dev")
    assert "Say whether it happened" in act(neha, rid, "reconcile", code="statement")
    assert "Pick a reason code" in act(neha, rid, "reconcile", outcome="did_not_happen")
    for what in ("reconcile", "check"):
        assert neha.post(f"{WS}/requests/{rid}/{what}", data={"csrf": "x"}).status_code == 403
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION


# ---- approval limits -------------------------------------------------------------------------
def test_two_admins_change_a_limit_from_the_controls_page(st: Stack) -> None:
    rid = approval_request(st)  # 20,000; Maya's limit is 15,000
    maya, ravi, neha = login(st, "rev-maya-dev"), login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/controls").text
    assert "maya@acme" in page and "15,000" in page
    form = {"csrf": csrf(page), "who": "maya@acme", "note": "covers for the lead"}
    for bad in ({}, {"limit": "abc"}, {"limit": "nan"}, {"limit": "5", "unlimited": "1"}):
        assert ravi.post(f"{WS}/controls/limits", data={**form, **bad}).status_code == 400
    page = ravi.post(f"{WS}/controls/limits", data={**form, "limit": "25,000"}).text
    assert "A second admin must publish it" in page and "You proposed this" in page
    pid = re.search(r"/controls/changes/(al_[0-9a-f]+)/withdraw", page).group(1)  # type: ignore[union-attr]
    url = f"{WS}/controls/changes/{pid}/publish"
    own = ravi.post(url, data={"csrf": csrf(page), "reason": "ship"})
    assert own.status_code == 400 and "someone else has to publish" in own.text
    assert maya.post(url, data={"csrf": "x", "reason": "me"}).status_code == 403  # not an admin
    assert "Above your approval limit" in maya.get(f"{WS}/requests/{rid}").text
    done = neha.post(url, data={"csrf": csrf(neha.get(f"{WS}/controls").text), "reason": "agreed"})
    assert "It applies from now on" in done.text and "25,000" in done.text
    assert "Approve and run" in maya.get(f"{WS}/requests/{rid}").text


def limit_all_but_ravi(st: Stack) -> None:
    book = st.world.gateway.approvers
    p = book.propose_limit(TENANT, "neha@acme", 10000, proposer="ravi@acme", note="new joiner")
    book.publish(TENANT, p.id, approver="maya@acme", reason="ok")


def test_break_glass_is_set_up_used_and_listed(st: Stack) -> None:
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    rid = lost_refund(st, False)
    said = {"outcome": "did_not_happen", "code": "provider_dashboard", "break_glass": "1"}
    page = ravi.get(f"{WS}/controls").text
    assert "Never used" in page
    form = {"csrf": csrf(page), "note": "one senior reviewer"}
    assert ravi.post(f"{WS}/controls/break-glass", data=form).status_code == 400  # nobody named, nor turned off
    page = ravi.post(f"{WS}/controls/break-glass", data={**form, "who": "ravi@acme"}).text
    pid = re.search(r"/controls/changes/(bg_[0-9a-f]+)/withdraw", page).group(1)  # type: ignore[union-attr]
    done = neha.post(f"{WS}/controls/changes/{pid}/publish",
                     data={"csrf": csrf(neha.get(f"{WS}/controls").text), "reason": "agreed"})
    assert "off → ravi@acme" in done.text
    assert 'name="break_glass"' not in ravi.get(f"{WS}/requests/{rid}").text  # Neha can still confirm
    assert "neha@acme can confirm this" in act(ravi, rid, "reconcile", **said)
    limit_all_but_ravi(st)
    assert 'name="break_glass"' in ravi.get(f"{WS}/requests/{rid}").text
    assert "Break-glass: closed without a second person" in act(ravi, rid, "reconcile", **said)
    assert st.world.gateway.get(TENANT, rid).state is RequestState.FAILED
    page = neha.get(f"{WS}/controls").text
    assert "Used 1 time." in page and rid in page


def test_the_queue_suggests_an_outcome_after_the_settlement_window(st: Stack) -> None:
    from datetime import timedelta

    rid, neha = lost_refund(st, False), login(st, "adm-neha-dev")
    st.world.gateway.suggest_outcomes(TENANT)
    assert "Suggested" not in neha.get(f"{WS}/queue").text  # sent just now
    st.world.toolbox.connectors["refund_payment"].settlement_window = timedelta(0)  # type: ignore[attr-defined]
    st.world.gateway.suggest_outcomes(TENANT)
    assert "Suggested: it did not happen" in neha.get(f"{WS}/queue").text
    page = neha.get(f"{WS}/requests/{rid}").text
    assert 'value="did_not_happen" selected' in page and "Suggestion: it did not happen" in page
    said = {"outcome": "did_not_happen", "code": "provider_dashboard"}
    assert "second person has to confirm" in act(neha, rid, "reconcile", **said)
    assert st.world.gateway.get(TENANT, rid).state is RequestState.NEEDS_RECONCILIATION


def test_trusting_callers_is_switched_by_two_admins_on_the_controls_page(st: Stack) -> None:
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/controls").text
    assert "Not trusted" in page
    page = ravi.post(f"{WS}/controls/caller-facts", data={"csrf": csrf(page), "on": "1", "note": "own backend"}).text
    assert "Trust facts sent by callers: off → on" in page and "Not trusted" in page
    pid = re.search(r"/controls/changes/(cf_[0-9a-f]+)/withdraw", page).group(1)  # type: ignore[union-attr]
    url = f"{WS}/controls/changes/{pid}/publish"
    assert ravi.post(url, data={"csrf": csrf(page), "reason": "x"}).status_code == 400
    done = neha.post(url, data={"csrf": csrf(neha.get(f"{WS}/controls").text), "reason": "agreed"}).text
    assert "decided on facts nobody verified" in done and "Propose turning it off" in done
    st.world.gateway._context = None
    out = st.world.gateway.decide(DecisionRequest(
        tenant_id=TENANT, action="refund_payment", args={"payment_id": "pay_A4", "amount": 20000},
        context={"profile": {"standing": "good"}, "history": {"refunds_30d": 0, "payment_amount": 25000}}))
    page = neha.get(f"{WS}/requests/{out.decision.request_id}").text
    assert "Decided on facts the caller sent. Nothing verified them." in page


def test_money_actions_by_the_assistant_are_switched_by_two_admins() -> None:
    st = build_stack()  # as it comes: blocked
    ravi, neha = login(st, "adm-ravi-dev"), login(st, "adm-neha-dev")
    page = ravi.get(f"{WS}/controls").text
    assert "The assistant can&#39;t ask for money actions." in page or "The assistant can't ask for money actions." in page
    wa(st, "please refund the late fee")
    assert st.world.gateway.list_requests(TENANT) and st.world.razorpay.refunds == {}  # a ticket, no refund request
    assert {r.request.action for r in st.world.gateway.list_requests(TENANT)} == {"create_ticket"}
    page = ravi.post(f"{WS}/controls/assistant-money", data={"csrf": csrf(page), "on": "1", "note": "wanted"}).text
    assert "Money actions by the assistant: off → on" in page
    pid = re.search(r"/controls/changes/(am_[0-9a-f]+)/withdraw", page).group(1)  # type: ignore[union-attr]
    url = f"{WS}/controls/changes/{pid}/publish"
    assert ravi.post(url, data={"csrf": csrf(page), "reason": "x"}).status_code == 400
    done = neha.post(url, data={"csrf": csrf(neha.get(f"{WS}/controls").text), "reason": "agreed"}).text
    assert "The assistant can ask for money actions." in done
    wa(st, "please refund the late fee")
    rec = next(r for r in st.world.gateway.list_requests(TENANT) if r.request.action == "refund_payment")
    page = neha.get(f"{WS}/requests/{rec.request.request_id}").text
    assert "The chat assistant asked for this." in page


def test_a_reviewer_can_ask_whether_a_refund_held(st: Stack) -> None:
    body, sig = st.whatsapp.inbound(ASHA, text="please refund the late fee")
    st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    rec = next(r for r in st.world.gateway.list_requests(TENANT) if r.request.action == "refund_payment")
    rid, neha = rec.request.request_id, login(st, "adm-neha-dev")
    assert "doesn&#39;t report a failure" in act(neha, rid, "confirm-reversal")
    st.world.razorpay.refunds[rec.result.reference]["status"] = "failed"
    page = act(neha, rid, "confirm-reversal")
    assert "failed at the provider afterwards" in page and "The provider says it failed afterwards" in page
    assert st.world.gateway.get(TENANT, rid).state is RequestState.REVERSED_BY_PROVIDER

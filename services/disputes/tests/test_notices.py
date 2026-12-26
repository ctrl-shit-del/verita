"""Telling customers how their dispute ended: once per outcome and channel, and only when it is final."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import NOW

from sandbox import TENANT
from sandbox.stack import Stack, build_stack
from verita_disputes import CaseStatus, Complaint, NoticeState, NoticeTemplates, Rail, TatTable
from verita_disputes.chat import describe, reversal_executed
from verita_gateway import RequestState

ASHA, MAIL = "919876500001", "asha@example.com"
CHANNELS = ("whatsapp", "widget", "email", "sms")


@pytest.fixture
def st() -> Stack:
    return build_stack(dispute_clock=lambda: NOW)


def clock(st: Stack) -> list[datetime]:
    at = [datetime.now(ZoneInfo("UTC"))]
    st.world.disputes.notices.clock = lambda: at[0]
    return at


def complain(st: Stack, utr: str, *channels: str, rail: Rail = Rail.UPI_P2P) -> Any:
    for ch in channels:
        case = st.world.disputes.intake(Complaint(channel=ch, reference=f"{ch}-{utr}", customer_id="cust_asha"),
                                        utr=utr, rail=rail)
    return case


def heard(st: Stack) -> dict[str, list[str]]:
    asha = st.world.directory.data["cust_asha"]["profile"]
    return {"whatsapp": st.whatsapp.texts_to(ASHA), "widget": [m["text"] for m in st.widget_outbox.drain("cust_asha")],
            "email": [m.text for m in st.mail.sent if m.to == asha["email"]],
            "sms": [t for p, t in st.sms.sent if p == ASHA]}


def finish(st: Stack, utr: str, *channels: str) -> Any:
    svc = st.world.disputes
    case = svc.submit(complain(st, utr, *channels).case_id)
    return svc.decide(case.case_id, by="maya@acme", accept=True, reason="files agree")


def states(st: Stack, case_id: str) -> list[tuple[str, str]]:
    return [(n.outcome, n.state.value) for n in st.world.disputes.notices.for_case(case_id)]


def test_one_message_on_every_channel_and_none_on_replay(st: Stack) -> None:
    svc = st.world.disputes
    complain(st, "UTR1001", "whatsapp")
    svc.intake(Complaint(channel="whatsapp", reference="wa-2", customer_id="cust_asha"), utr="UTR1001",
               rail=Rail.UPI_P2P)  # complained there twice
    case = finish(st, "UTR1001", *CHANNELS, "udir", "app")
    assert not any(heard(st).values())  # queued, not sent, while the reviewer's page loads
    assert svc.notices.run_once() == 4
    said = heard(st)
    for ch in CHANNELS:
        assert len(said[ch]) == 1, ch
        assert case.case_id in said[ch][0] and "Rs 1,500" in said[ch][0] and "REV-" in said[ch][0]
    assert len(states(st, case.case_id)) == 4  # nothing for the app or the portal, which we can't write to
    svc.notices.outcome(svc.get(case.case_id))
    svc.notices._behind = True  # a restart looks through every case again
    assert svc.notices.run_once() == 0 and len(st.mail.sent) == 1


def test_nothing_is_said_before_it_is_final(st: Stack) -> None:
    svc = st.world.disputes
    case = svc.submit(complain(st, "UTR1001", "whatsapp").case_id)
    gw = st.world.gateway
    token = gw.approve(TENANT, case.request_id, approver="maya@acme", reason="ok")
    svc.notices.outcome(case)
    svc.notices.run_once()
    assert gw.get(TENANT, case.request_id).state is not RequestState.EXECUTED and not heard(st)["whatsapp"]
    ops = st.world.dispute_ops
    real, ops.on_reversal = ops.reverse, None

    def lost(**kw: Any) -> None:
        real(**kw)
        raise TimeoutError

    ops.reverse = lost
    svc.after_review(case.request_id, approved=True, token=token, by="maya@acme", reason="ok")
    svc.notices.run_once()
    assert gw.get(TENANT, case.request_id).state is RequestState.NEEDS_RECONCILIATION and not heard(st)["whatsapp"]
    gw.reconcile(TENANT, case.request_id, happened=True, reviewer="neha@acme", reason="posted",
                 reference=gw.check_provider(TENANT, case.request_id, by="neha@acme").reference)
    svc.after_reconcile(case.request_id, happened=True, by="neha@acme")
    svc.notices.run_once()
    assert ["REV-" in t for t in heard(st)["whatsapp"]] == [True]


def test_a_rejection_gives_the_reason_and_how_to_escalate(st: Stack) -> None:
    case = finish(st, "UTR1002", "whatsapp")
    assert case.status is CaseStatus.REJECTED
    st.world.disputes.notices.run_once()
    text = heard(st)["whatsapp"][0]
    assert "money reached the receiver" in text and "files agree" not in text  # never the reviewer's own words
    assert "grievance@acme-lending.example" in text and "https://cms.rbi.org.in" in text
    assert "under the Reserve Bank – Integrated Ombudsman Scheme, 2026" in text  # noqa: RUF001 (paras 4.9, 5.4(c))
    assert "within one month" in text and "30 days" not in text  # para 5.4(c)


def test_compensation_is_its_own_message(st: Stack) -> None:
    svc = st.world.disputes  # an ATM withdrawal: we are the issuer, and our customer is the payee
    svc.sources.load("atm_l.csv", b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
                                  b"A1,ATM1,cust_asha,650.00,DEBIT,2026-12-16T10:00:00+05:30,atm")
    svc.sources.load("atm_s.csv", b"utr,rrn,amount,credit_status,settlement_date\nATM1,,650.00,N,2026-12-17")
    complain(st, "ATM1", "sms", rail=Rail.ATM)
    case = finish(st, "ATM1", "sms")
    svc.notices.run_once()
    assert states(st, case.case_id) == [("reversed", "sent"), ("compensation", "sent")]
    assert "Rs 400" in heard(st)["sms"][1] and "4 day(s) late" in heard(st)["sms"][1]


def test_the_beneficiary_bank_does_not_tell_the_payer_that_money_reached_them() -> None:
    """The reversal goes to the payer's bank and the compensation to the beneficiary: neither is in their account."""
    st = build_stack(dispute_clock=lambda: NOW, dispute_role="beneficiary_bank")
    case = finish(st, "UTR1011", "sms")
    st.world.disputes.notices.run_once()
    assert len(st.world.dispute_ops.credits) == 1 and states(st, case.case_id) == [("reversed", "sent")]
    text = heard(st)["sms"][0]
    assert "back to your bank" in text and "to your account. Our" not in text and "Rs 400" not in text
    what, then = describe(st.world.disputes, case)
    assert "sent back to your bank" in what and "compensation" not in then
    assert not reversal_executed(st.world.disputes, case)


def test_a_failed_send_is_tried_again_and_never_blocks_the_outcome(st: Stack) -> None:
    at, svc = clock(st), st.world.disputes
    box, real = st.service.outboxes["whatsapp"], st.service.outboxes["whatsapp"].deliver

    def down(*a: Any, **kw: Any) -> None:
        raise ConnectionError(f"no route for {ASHA}")

    box.deliver = down  # type: ignore[method-assign]
    case = finish(st, "UTR1001", "whatsapp", "email")
    assert case.status is CaseStatus.RESOLVED
    assert svc.notices.run_once() == 1 and svc.notices.run_once() == 0
    n = svc.notices.for_case(case.case_id)[0]
    assert (n.state, n.attempts, n.error) == (NoticeState.QUEUED, 1, "ConnectionError")
    at[0] += timedelta(minutes=2)
    svc.notices.run_once()
    n = svc.notices.for_case(case.case_id)[0]
    assert n.attempts == 2 and n.next_at - at[0] == timedelta(minutes=5)
    box.deliver = real  # type: ignore[method-assign]
    at[0] += timedelta(minutes=6)
    assert svc.notices.run_once() == 1 and len(heard(st)["whatsapp"]) == 1 and len(st.mail.sent) == 1
    box.deliver = down  # type: ignore[method-assign]
    other = finish(st, "UTR1008", "whatsapp")
    for _ in range(12):
        at[0] += timedelta(days=2)
        svc.notices.run_once()
    n = svc.notices.for_case(other.case_id)[0]
    assert n.state is NoticeState.FAILED and n.attempts == 7
    box.deliver = real  # type: ignore[method-assign]
    assert svc.notices.send_again(other.case_id, n.id, by="maya@acme") and svc.notices.run_once() == 1
    assert not svc.notices.send_again(other.case_id, n.id, by="maya@acme")


def test_a_message_that_may_have_arrived_is_left_to_a_person(st: Stack) -> None:
    at, svc = clock(st), st.world.disputes

    def lost(*a: Any, **kw: Any) -> None:
        raise TimeoutError

    st.service.outboxes["email"].deliver = lost  # type: ignore[method-assign]
    case = finish(st, "UTR1001", "email")
    svc.notices.run_once()
    at[0] += timedelta(days=3)
    assert svc.notices.run_once() == 0 and states(st, case.case_id) == [("reversed", "unclear")]
    case = finish(st, "UTR1008", "sms")
    taken = svc.store.claim_notice(TENANT, at[0], timedelta(minutes=10))  # and then the server dies
    assert taken is not None and svc.notices.run_once() == 0
    at[0] += timedelta(minutes=11)
    assert svc.notices.run_once() == 0 and states(st, case.case_id) == [("reversed", "unclear")]


def test_the_next_message_on_that_channel_knows_the_outcome(st: Stack) -> None:
    case = finish(st, "UTR1001", "whatsapp")
    st.world.disputes.notices.run_once()
    body, sig = st.whatsapp.inbound(ASHA, text="hello")
    st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    said = st.service.transcript("whatsapp", ASHA)
    assert said[0]["role"] == "user" and case.case_id in said[1]["content"] and "returned" in said[1]["content"]
    assert said[2] == {"role": "user", "content": "hello"}


def test_only_the_customer_of_the_case_is_told(st: Stack) -> None:
    svc = st.world.disputes
    complain(st, "UTR1001", "whatsapp")
    svc.intake(Complaint(channel="email", reference="x", customer_id="cust_vikram"), utr="UTR1001", rail=Rail.UPI_P2P)
    svc.intake(Complaint(channel="sms", reference="y"), utr="UTR1001", rail=Rail.UPI_P2P)
    case = finish(st, "UTR1001", "whatsapp")
    svc.notices.run_once()
    assert [n.channel for n in svc.notices.for_case(case.case_id)] == ["whatsapp"]
    st.service.handle("email", "vikram@example.com", "cust_vikram", "hi")
    theirs = st.service.store.load("email", "vikram@example.com")[0].session_id
    assert st.service.address_for("email", theirs, "cust_asha") != "vikram@example.com"
    assert st.service.address_for("app", "x", "cust_asha") is None


def test_a_refund_that_fails_later_is_told_once() -> None:
    st = build_stack(dispute_clock=lambda: NOW, assistant_money=True)
    rz, svc = st.world.razorpay, st.world.disputes
    rz.payments["pay_A3"]["rrn"] = "635800000088"
    svc.sources.load("ledger_r.csv", b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
                                     b"L9,635800000088,cust_asha,400.00,DEBIT,2026-12-24T10:00:00+05:30,upi_p2m")
    body, sig = st.whatsapp.inbound(ASHA, text="please refund the late fee")
    st.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})

    def event(name: str) -> None:
        b, s = rz.settle(next(iter(rz.refunds)), name)
        r = st.client.post("/v1/webhooks/razorpay", content=b,
                           headers={"X-Razorpay-Signature": s, "x-razorpay-event-id": name})
        assert r.status_code == 200

    event("processed")
    case = svc.submit(complain(st, "635800000088", "whatsapp", "email", rail=Rail.UPI_P2M).case_id)
    assert case.status is CaseStatus.RESOLVED and svc.notices.run_once() == 0  # nothing was done for this case
    before = len(heard(st)["whatsapp"])
    event("failed")
    event("failed")
    svc.notices.run_once()
    said = heard(st)
    assert len(said["whatsapp"]) == before + 1 and "opened your report again" in said["whatsapp"][-1]
    assert len(said["email"]) == 1 and states(st, case.case_id) == [("reopened", "sent")] * 2


def test_news_that_stopped_being_true_is_not_sent(st: Stack) -> None:
    svc = st.world.disputes
    case = finish(st, "UTR1001", "whatsapp")
    svc.notices._final = lambda *a: None  # type: ignore[method-assign]  # the provider took it back meanwhile
    svc.notices.run_once()
    assert states(st, case.case_id) == [("reversed", "dropped")] and not heard(st)["whatsapp"]


def test_cases_closed_before_this_existed_stay_quiet(st: Stack) -> None:
    svc = st.world.disputes
    notices, svc.notices = svc.notices, None
    case = finish(st, "UTR1001", "whatsapp")
    old = svc.get(case.case_id)
    for h in old.history:
        h.pop("request_id", None) if h["event"] == "executed" else None
    svc.store.save(old)
    svc.notices = notices
    assert notices.run_once() == 0 and notices.for_case(case.case_id) == []


def test_a_queue_that_could_not_be_written_catches_up(st: Stack) -> None:
    svc = st.world.disputes
    svc.notices.run_once()
    real = svc.store.add_notice
    svc.store.add_notice = lambda n: (_ for _ in ()).throw(OSError())
    assert finish(st, "UTR1001", "whatsapp").status is CaseStatus.RESOLVED
    svc.store.add_notice = real
    assert svc.notices.run_once() == 1


def test_templates_are_checked_when_loaded(tmp_path: Any) -> None:
    from sandbox import ROOT

    tat = TatTable.load(ROOT / "policies/regulatory/rbi-dpcp-2026.yaml")
    path = ROOT / "policies/notices/dispute-outcomes.yaml"
    assert "{" not in NoticeTemplates.load(path, tat, grievance_contact="g@x").escalation
    with pytest.raises(ValueError, match="grievance contact"):
        NoticeTemplates.load(path, tat, grievance_contact=" ")
    text = path.read_text()
    for old, new, why in (("  reopened:", "  other:", "no wording"), ("{days}", "{dayz}", "unknown field"),
                          ("{reason} {escalation}", "{reason}", "escalate")):
        bad = tmp_path / "bad.yaml"
        bad.write_text(text.replace(old, new))
        with pytest.raises(ValueError, match=why):
            NoticeTemplates.load(bad, tat, grievance_contact="g@x")


def test_notices_in_postgres() -> None:
    psycopg = pytest.importorskip("psycopg")
    from verita_channels.stores import migrate as migrate_channels
    from verita_disputes import migrate as migrate_disputes
    from verita_ledger import migrate as migrate_ledger

    admin = os.environ.get("VERITA_TEST_ADMIN_DSN", "postgresql://verita@/verita?host=/tmp&port=5433")
    app = os.environ.get("VERITA_TEST_APP_DSN", "postgresql://verita_app:verita_app@/verita?host=/tmp&port=5433")
    try:
        psycopg.connect(admin, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("no Postgres available")
    migrate_ledger(admin)
    migrate_disputes(admin)
    migrate_channels(admin)
    tenant = f"t_{uuid.uuid4().hex[:8]}"
    first = build_stack(tenant=tenant, pg_dsn=app, dispute_clock=lambda: NOW)
    case = finish(first, "UTR1001", "whatsapp", "sms")
    again = build_stack(tenant=tenant, pg_dsn=app, reuse=first, dispute_clock=lambda: NOW)  # restarted before sending
    store = first.world.disputes.store
    late = datetime.now(ZoneInfo("UTC")) + timedelta(minutes=1)
    a = store.claim_notice(tenant, late, timedelta(minutes=10))
    b = again.world.disputes.store.claim_notice(tenant, late, timedelta(minutes=10))
    assert {a.channel, b.channel} == {"whatsapp", "sms"}
    assert store.claim_notice(tenant, late, timedelta(minutes=10)) is None
    a.state = NoticeState.QUEUED
    store.save_notice(a)
    assert again.world.disputes.notices.run_once() == 1 and first.world.disputes.notices.run_once() == 0
    assert store.claim_notice(tenant, late + timedelta(hours=1), timedelta(minutes=10)) is None
    assert sorted(n.state.value for n in store.notices(tenant, case.case_id)) == ["sent", "unclear"]
    other = f"t_{uuid.uuid4().hex[:8]}"
    assert store.notices(other, case.case_id) == []
    with psycopg.connect(app) as conn:
        conn.execute("SELECT set_config('verita.tenant_id', %s, false)", (other,))
        assert conn.execute("SELECT count(*) FROM dispute_notices").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO dispute_notices (tenant_id, case_id, notice_id, state, next_at, doc) "
                         "VALUES (%s, 'c', 'n', 'queued', now(), '{}')", (tenant,))

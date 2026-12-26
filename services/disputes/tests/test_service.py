"""Dispute lifecycle: intake, governed actions, overrides, fresh checks, compensation, evidence packs."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import AT_THE_BENEFICIARY_BANK

from sandbox import TENANT
from sandbox.disputes_data import add_settlement
from verita_disputes import Action, CaseStatus, Complaint, DisputeError, Rail
from verita_disputes.evidence import build_pack, pack_pdf
from verita_gateway import RequestState


def open_case(world: Any, utr: str, channel: str = "whatsapp", ref: str = "m1", rail: Rail = Rail.UPI_P2P) -> Any:
    return world.disputes.intake(Complaint(channel=channel, reference=ref, customer_id="cust_asha"), utr=utr,
                                 rail=rail)


def test_complaints_from_every_channel_join_one_case(world: Any) -> None:
    a = open_case(world, "UTR1001", "whatsapp", "wa-1")
    b = open_case(world, "utr1001 ", "email", "<m@x>")
    c = open_case(world, "UTR1001", "udir", "UDIR-77")
    again = open_case(world, "UTR1001", "email", "<m@x>")  # redelivery
    assert a.case_id == b.case_id == c.case_id == again.case_id
    assert [x.channel for x in again.complaints] == ["whatsapp", "email", "udir"]
    assert len(world.disputes.store.cases(TENANT)) == 1


def test_recommendation_cites_regulation_reconciliation_and_lines(world: Any) -> None:
    case = open_case(world, "UTR1001")
    rec = case.recommendation
    assert rec.action is Action.REVERSE and rec.rule == "RA-7"
    assert rec.cites[:3] == ["DPCP-UPI-P2P", "para 4.6", "RC-5"] and any("settlement_day.csv#" in c for c in rec.cites)
    assert case.deadline.citation.startswith("RBI (Digital Payments - Customer Protection) Directions, 2026")


def test_reversal_waits_for_a_person_in_shadow_mode(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1001").case_id)
    assert case.status is CaseStatus.AWAITING_DECISION and world.dispute_ops.reversals == {}
    req = world.gateway.get(TENANT, case.request_id)
    assert req.decision.matched_clause == "DR-9" and req.request.requested_by == "dispute-engine"
    done = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement R confirms")
    assert done.status is CaseStatus.RESOLVED
    assert next(iter(world.dispute_ops.reversals.values()))["amount_paise"] == 150000
    assert world.disputes.store.shadow(TENANT)[0].agreed


def test_reversal_is_blocked_if_settlement_later_shows_credit(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1008").case_id)  # no settlement yet, all responses failed
    add_settlement(world.disputes.sources, "UTR1008", "C")  # the beneficiary was credited after all
    after = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="looks failed")
    assert world.dispute_ops.reversals == {}
    assert world.gateway.get(TENANT, case.request_id).state is RequestState.BLOCKED
    assert after.status is CaseStatus.ESCALATED


def test_wrong_amount_or_outcome_can_never_reverse(world: Any) -> None:
    from verita_gateway import DecisionRequest

    case = open_case(world, "UTR1002")  # credited
    for args in ({"amount_paise": 200000}, {"amount_paise": 999999}):
        out = world.gateway.decide(DecisionRequest(
            tenant_id=TENANT, action="reverse_payment", requested_by="dispute-engine",
            args={"case_id": case.case_id, "utr": case.utr, "rail": "upi_p2p", **args},
            context=world.disputes.facts(case, "dispute-engine")))
        assert out.state is RequestState.ESCALATED and out.token is None


def test_override_is_recorded_and_governed(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1002").case_id)  # recommends rejection
    assert world.gateway.get(TENANT, case.request_id).request.action == "reject_dispute"
    with pytest.raises(DisputeError):
        world.disputes.decide(case.case_id, by="maya@acme", accept=False, reason="customer insists")
    after = world.disputes.decide(case.case_id, by="maya@acme", accept=False, alternative=Action.REVERSE,
                                  reason="customer insists")
    shadow = world.disputes.store.shadow(TENANT)[0]
    assert shadow.error == "would_have_rejected_wrongly"
    # the override itself goes through policy: credited payments can't be reversed by anyone
    assert after.status is CaseStatus.ESCALATED and world.dispute_ops.reversals == {}
    assert world.gateway.get(TENANT, after.request_id).decision.matched_clause == "DR-0"


def test_requester_cannot_approve_own_override(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1001").case_id)
    after = world.disputes.decide(case.case_id, by="maya@acme", accept=False, alternative=Action.RAISE_PARTNER,
                                  reason="ask the beneficiary bank first")
    assert after.status is CaseStatus.AWAITING_DECISION  # DP-0 is automatic only for pending/conflict
    from verita_gateway import GatewayError

    with pytest.raises(GatewayError, match="someone else"):
        world.gateway.approve(TENANT, after.request_id, approver="maya@acme", reason="mine")
    assert world.dispute_portal.raised == {}
    world.gateway.approve(TENANT, after.request_id, approver="ravi@acme", reason="second pair of eyes")


def test_pending_case_at_deadline_is_chased_on_the_portal(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1004").case_id)
    assert case.status is CaseStatus.WAITING_ON_PARTNER and case.partner_reference.startswith("UDIR-")
    again = world.disputes.submit(case.case_id)
    assert len(world.dispute_portal.raised) == 1 and again.partner_reference == case.partner_reference


@AT_THE_BENEFICIARY_BANK
def test_late_reversal_pays_compensation_from_the_table(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1011").case_id)  # 4 days past T+1
    done = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="confirmed")
    credit = next(iter(world.dispute_ops.credits.values()))
    assert credit["payee"] == "beneficiary" and credit["amount_rupees"] == 400 == done.deadline.compensation_due
    comp = next(r for r in world.gateway.list_requests(TENANT) if r.request.action == "pay_compensation")
    assert comp.decision.matched_clause == "DC-9" and comp.state is RequestState.EXECUTED


@AT_THE_BENEFICIARY_BANK
def test_inflated_compensation_is_refused(world: Any) -> None:
    from verita_gateway import DecisionRequest

    case = world.disputes.decide(world.disputes.submit(open_case(world, "UTR1011").case_id).case_id,
                                 by="maya@acme", accept=True, reason="ok")
    out = world.gateway.decide(DecisionRequest(
        tenant_id=TENANT, action="pay_compensation", requested_by="dispute-engine",
        args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": 5000, "days_late": 50,
              "payee": "beneficiary"},
        context=world.disputes.facts(case, "dispute-engine")))
    assert out.token is None and out.decision.matched_clause == "DC-0"


def test_conflicts_and_unknown_references_go_to_people(world: Any) -> None:
    for utr in ("UTR1005", "UTR1006", "UTR1007"):
        case = world.disputes.submit(open_case(world, utr, ref=utr).case_id)
        assert case.status is CaseStatus.ESCALATED and case.request_id is None


@AT_THE_BENEFICIARY_BANK
def test_evidence_pack_has_lines_rules_decisions_and_verifies(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1011").case_id)
    case = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement R")
    pack = build_pack(case, world.gateway, world.evidence)
    assert pack["reconciliation"]["rule"] == "RC-5" and pack["deadline"]["compensation_due"] == 400
    assert {d["action"] for d in pack["decisions"]} == {"reverse_payment", "pay_compensation"}
    assert any(d["approver"] == "maya@acme" for d in pack["decisions"])
    assert pack["evidence_chain"]["verified"] and len(pack["pack_sha256"]) == 64
    assert pack_pdf(pack)[:5] == b"%PDF-"


def test_cases_survive_restart_on_postgres() -> None:
    import os
    import uuid

    import psycopg
    from conftest import NOW

    from sandbox import build_world
    from sandbox.simulated_model import SimulatedModel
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
    tenant = f"t_{uuid.uuid4().hex[:8]}"
    w = build_world(SimulatedModel(), tenant=tenant, pg_dsn=app, dispute_clock=lambda: NOW)
    case = w.disputes.submit(open_case(w, "UTR1001").case_id)
    restarted = build_world(SimulatedModel(), tenant=tenant, pg_dsn=app, reuse=w, dispute_clock=lambda: NOW)
    done = restarted.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="after restart")
    assert done.status is CaseStatus.RESOLVED and len(restarted.disputes.store.shadow(tenant)) == 1
    other = build_world(SimulatedModel(), tenant=f"t_{uuid.uuid4().hex[:8]}", pg_dsn=app, dispute_clock=lambda: NOW)
    assert other.disputes.store.cases(other.disputes.tenant_id) == []


def test_portal_feed_joins_existing_cases(world: Any) -> None:
    app_case = open_case(world, "UTR1001", "app", "app-9")
    feed = (b"complaint_ref,utr,rail,raised_at,remarks\n"
            b"UDIR-42,UTR1001,upi_p2p,2026-12-25T09:00:00+05:30,beneficiary not credited\n"
            b"UDIR-43,UTR1009,upi_p2m,2026-12-25T09:05:00+05:30,merchant says not received\n")
    cases = world.disputes.intake_portal_feed(feed)
    assert cases[0].case_id == app_case.case_id and [c.channel for c in cases[0].complaints] == ["app", "udir"]
    assert cases[1].rail is Rail.UPI_P2M and cases[1].deadline.rule_id == "DPCP-UPI-P2M"
    assert len(world.disputes.intake_portal_feed(feed)) == 2 and len(world.disputes.store.cases(TENANT)) == 2


def test_a_payment_with_an_unknown_outcome_is_not_sent_again(world) -> None:  # type: ignore[no-untyped-def]
    case = world.disputes.submit(open_case(world, "UTR1001").case_id)
    real, sent = world.dispute_ops.reverse, []

    def times_out(**kw):  # type: ignore[no-untyped-def]
        sent.append(kw)
        raise TimeoutError

    world.dispute_ops.reverse = times_out
    case = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement shows R")
    assert case.status is CaseStatus.ESCALATED and case.history[-1]["event"] == "outcome_unknown"
    world.dispute_ops.reverse = real
    again = world.disputes.submit(case.case_id)  # someone presses the button again
    assert again.request_id == case.request_id and len(sent) == 1 and world.dispute_ops.reversals == {}


def unclear_reversal(world, happened: bool):  # type: ignore[no-untyped-def]
    """The back office's answer is lost, after (or before) it moved the money."""
    case = world.disputes.submit(open_case(world, "UTR1011").case_id)
    ops = world.dispute_ops
    real, posted = ops.reverse, ops.on_reversal

    def lost(**kw):  # type: ignore[no-untyped-def]
        if happened:
            ops.on_reversal = None
            real(**kw)
        raise TimeoutError

    ops.reverse = lost
    case = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement shows R")
    ops.reverse, ops.on_reversal = real, posted
    return case


@AT_THE_BENEFICIARY_BANK
def test_confirming_an_unclear_reversal_resolves_the_case_and_pays_compensation(world) -> None:  # type: ignore[no-untyped-def]
    case = unclear_reversal(world, True)
    found = world.gateway.check_provider(TENANT, case.request_id, by="neha@acme")
    assert found.found and found.reference.startswith("REV-")
    world.gateway.reconcile(TENANT, case.request_id, happened=True, reviewer="neha@acme", reason="posting seen",
                            reference=found.reference)
    assert world.disputes.after_reconcile(case.request_id, happened=True, by="neha@acme")
    done = world.disputes.get(case.case_id)
    assert done.status is CaseStatus.RESOLVED and len(world.dispute_ops.reversals) == 1
    assert [c["amount_rupees"] for c in world.dispute_ops.credits.values()] == [400] == [done.deadline.compensation_due]


@AT_THE_BENEFICIARY_BANK
def test_an_unclear_reversal_that_never_happened_can_be_submitted_again(world) -> None:  # type: ignore[no-untyped-def]
    case = unclear_reversal(world, False)
    world.gateway.reconcile(TENANT, case.request_id, happened=False, reviewer="neha@acme", reason="no posting")
    world.disputes.after_reconcile(case.request_id, happened=False, by="neha@acme")
    assert world.disputes.get(case.case_id).status is CaseStatus.RECOMMENDED
    again = world.disputes.submit(case.case_id)
    assert again.request_id != case.request_id
    world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="second try")
    assert len(world.dispute_ops.reversals) == 1


@AT_THE_BENEFICIARY_BANK
@pytest.mark.parametrize("happened", [True, False])
def test_unclear_compensation_is_paid_exactly_once(world, happened: bool) -> None:  # type: ignore[no-untyped-def]
    ops, real = world.dispute_ops, world.dispute_ops.credit_compensation

    def lost(**kw):  # type: ignore[no-untyped-def]
        if happened:
            real(**kw)
        raise TimeoutError

    ops.credit_compensation = lost
    case = world.disputes.submit(open_case(world, "UTR1011").case_id)
    world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement shows R")
    ops.credit_compensation = real
    rid = world.gateway.list_requests(TENANT, {RequestState.NEEDS_RECONCILIATION})[0].request.request_id
    found = world.gateway.check_provider(TENANT, rid, by="neha@acme")
    assert found.found is happened
    world.gateway.reconcile(TENANT, rid, happened=happened, reviewer="neha@acme", reason="checked",
                            reference=found.reference)
    assert world.disputes.after_reconcile(rid, happened=happened, by="neha@acme")
    assert len(ops.credits) == 1


@AT_THE_BENEFICIARY_BANK
def test_compensation_counts_days_until_the_money_moved_not_until_someone_checked(world) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, timedelta

    clock = world.disputes.clock
    case = unclear_reversal(world, True)
    moved_on = world.disputes.tat.today(clock())
    world.gateway._store.transition(TENANT, case.request_id, {RequestState.NEEDS_RECONCILIATION},
                                    RequestState.NEEDS_RECONCILIATION,
                                    connector_called_at=clock().astimezone(UTC))
    world.disputes.clock = lambda: clock() + timedelta(days=3)
    ref = world.gateway.check_provider(TENANT, case.request_id, by="neha@acme").reference
    world.gateway.reconcile(TENANT, case.request_id, happened=True, reviewer="neha@acme", reason="ok", reference=ref)
    world.disputes.after_reconcile(case.request_id, happened=True, by="neha@acme")
    done = world.disputes.get(case.case_id)
    assert done.resolved_on == moved_on
    assert [c["amount_rupees"] for c in world.dispute_ops.credits.values()] == [400]  # not 700


def test_a_wallet_payment_takes_the_rail_from_the_ledger(world: Any) -> None:
    world.disputes.sources.load("ledger_wallet.csv", (
        b"txn_id,utr,customer_id,amount,status,posted_at,rail,rode_on\n"
        b"W1,WAL1,cust_asha,80.00,DEBIT,2026-12-24T19:30:00Z,ppi_off_us,imps\n"
        b"W2,WAL2,cust_asha,80.00,DEBIT,2026-12-24T10:00:00+05:30,ppi_off_us,"))
    case = open_case(world, "WAL1", rail=Rail.PPI_OFF_US)
    assert case.rode_on is Rail.IMPS and case.deadline.rule_id == "DPCP-PPI-OFF-US/DPCP-IMPS"
    assert str(case.txn_date) == "2026-12-25" and str(case.deadline.due) == "2026-12-26"  # 01:00 on the 25th in India
    assert open_case(world, "WAL2", rail=Rail.PPI_OFF_US).deadline is None
    told = open_case(world, "WAL2", ref="m2", rail=Rail.PPI_OFF_US)
    assert told.deadline is None
    known = world.disputes.intake(Complaint(channel="branch", reference="b"), utr="WAL2", rail=Rail.PPI_OFF_US,
                                  rode_on=Rail.UPI_P2P)
    assert known.deadline.rule_id == "DPCP-PPI-OFF-US/DPCP-UPI-P2P"


# ---- our role --------------------------------------------------------------------------------------
def settle(world: Any, utr: str, status: str, day: str) -> None:
    world.disputes.sources.load(f"settlement_{utr}_{status}.csv", (
        f"utr,rrn,amount,credit_status,settlement_date\n{utr},,650.00,{status},{day}").encode())


def test_an_originator_disputes_the_beneficiary_bank_and_pays_nothing(world: Any) -> None:
    svc = world.disputes
    case = open_case(world, "UTR1011")  # four days late, and the money isn't back
    rec, dl = case.recommendation, case.deadline
    assert (rec.action, rec.rule, rec.against) == (Action.RAISE_PARTNER, "RA-8", "beneficiary_bank")
    assert not dl.ours and (dl.days_late, dl.compensation_due) == (4, 400)
    assert "The beneficiary bank has to settle it" in rec.because and "owes the beneficiary Rs 400" in rec.because
    case = svc.submit(case.case_id)
    assert world.gateway.get(TENANT, case.request_id).request.args["against"] == "beneficiary_bank"
    case = svc.decide(case.case_id, by="maya@acme", accept=True, reason="not in our statement")
    assert case.status is CaseStatus.WAITING_ON_PARTNER and case.deadline.days_late == 4  # still followed
    assert svc.submit(case.case_id).status is CaseStatus.WAITING_ON_PARTNER and len(world.dispute_portal.raised) == 1
    assert world.dispute_ops.reversals == world.dispute_ops.credits == {}

    settle(world, "UTR1011", "R", "2026-12-24")  # it came back three days after the 21st
    case = svc.refresh(case.case_id)
    assert case.status is CaseStatus.RECOMMENDED and case.recommendation.rule == "RA-7"
    assert case.deadline.days_late == 3  # their delay ends when we got the money
    svc.submit(case.case_id)
    done = svc.decide(case.case_id, by="maya@acme", accept=True, reason="the money is back")
    assert done.status is CaseStatus.RESOLVED and len(world.dispute_ops.reversals) == 1
    assert world.dispute_ops.credits == {}  # what they owe the beneficiary never comes out of our account
    owed = next(h for h in done.history if h["event"] == "compensation_owed_by_partner")
    assert (owed["party"], owed["payee"], owed["amount_rupees"]) == ("beneficiary_bank", "beneficiary", 300)


def test_an_originator_cannot_reverse_or_compensate_by_hand_either(world: Any) -> None:
    from verita_gateway import DecisionRequest

    svc = world.disputes
    case = svc.submit(open_case(world, "UTR1011").case_id)
    after = svc.decide(case.case_id, by="maya@acme", accept=False, alternative=Action.REVERSE, reason="be generous")
    assert after.status is CaseStatus.ESCALATED and world.dispute_ops.reversals == {}
    assert world.gateway.get(TENANT, after.request_id).decision.matched_clause == "DR-6"
    out = world.gateway.decide(DecisionRequest(
        tenant_id=TENANT, action="pay_compensation", requested_by="maya@acme", context={},
        args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": 400, "days_late": 4, "payee": "beneficiary"}))
    assert out.token is None and out.decision.matched_clause == "DC-3"


@AT_THE_BENEFICIARY_BANK
def test_compensation_goes_only_to_the_payee_of_the_row(world: Any) -> None:
    from verita_gateway import DecisionRequest

    case = open_case(world, "UTR1011")
    for payee, clause in (("account_holder", "DC-4"), ("beneficiary", "DC-9")):
        out = world.gateway.decide(DecisionRequest(
            tenant_id=TENANT, action="pay_compensation", requested_by="dispute-engine", context={},
            args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": 400, "days_late": 4, "payee": payee}))
        assert out.decision.matched_clause == clause


@AT_THE_BENEFICIARY_BANK
def test_money_that_was_sent_back_is_not_sent_twice(world: Any) -> None:
    svc = world.disputes
    settle(world, "UTR1011", "R", "2026-12-23")  # we returned it, two days late
    case = svc.submit(open_case(world, "UTR1011").case_id)
    assert case.status is CaseStatus.RESOLVED and case.recommendation.rule == "RA-9"
    assert world.dispute_ops.reversals == {} and str(case.resolved_on) == "2026-12-23"
    assert [(c["payee"], c["amount_rupees"]) for c in world.dispute_ops.credits.values()] == [("beneficiary", 200)]


def test_a_late_reversal_found_in_the_ledger_is_checked_for_compensation(world: Any) -> None:
    world.disputes.sources.load("atm.csv", (
        b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
        b"A1,ATM1,cust_asha,500.00,DEBIT,2026-12-10T10:00:00+05:30,atm\n"
        b"A2,ATM1,cust_asha,500.00,REVERSAL,2026-12-18T10:00:00+05:30,atm"))
    case = world.disputes.submit(open_case(world, "ATM1", rail=Rail.ATM).case_id)
    assert case.status is CaseStatus.RESOLVED and world.dispute_ops.credits == {}  # it may have been paid with it
    note = next(h for h in case.history if h["event"] == "compensation_needs_review")
    assert note["owed_in_all"] == 300


def test_the_role_has_to_be_declared(world: Any) -> None:
    from verita_disputes import DisputeService

    kw = {"tenant_id": TENANT, "gateway": world.gateway, "sources": world.disputes.sources, "tat": world.disputes.tat}
    with pytest.raises(TypeError, match="role"):
        DisputeService(**kw)
    with pytest.raises(ValueError, match="lender"):
        DisputeService(**kw, role="lender")


# ---- para 4.6: credit the customer the day the money comes back --------------------------------------
def test_money_that_came_back_today_is_due_today(world: Any) -> None:
    svc = world.disputes
    case = open_case(world, "UTR1001")  # paid on the 24th, back on the 25th, which is today
    p = case.pass_through
    assert (str(p.received_on), p.due, p.breached, p.credited_on) == ("2026-12-25", p.received_on, False, None)
    assert "para 4.6" in p.citation and "para 4.6" in case.recommendation.cites
    svc.submit(case.case_id)
    done = svc.decide(case.case_id, by="maya@acme", accept=True, reason="settlement R")
    assert str(done.pass_through.credited_on) == "2026-12-25" and not done.pass_through.breached
    assert not any(h["event"] == "pass_through_breached" for h in done.history)


def test_holding_on_to_returned_money_is_flagged_as_a_breach(world: Any) -> None:
    from datetime import timedelta

    svc, start = world.disputes, world.disputes.clock()
    case = open_case(world, "UTR1001")
    svc.clock = lambda: start + timedelta(days=2)
    case = svc.refresh(svc.refresh(case.case_id).case_id)
    assert case.pass_through.breached and case.pass_through.days_late == 2 and case.deadline.days_left == -2
    assert case.deadline.days_late == case.deadline.compensation_due == 0  # the beneficiary bank was in time
    svc.submit(case.case_id)
    svc.clock = lambda: start + timedelta(days=3)
    done = svc.decide(case.case_id, by="maya@acme", accept=True, reason="settlement R")
    assert done.pass_through.days_late == 3 and str(done.pass_through.credited_on) == "2026-12-28"
    assert [h["event"] for h in done.history].count("pass_through_breached") == 1
    assert world.dispute_ops.credits == {}  # the Directions set no amount for it: a person decides
    pack = build_pack(done, world.gateway, world.evidence)
    assert pack["pass_through"]["breached"] and pack["pass_through"]["due"] == "2026-12-25"
    assert pack_pdf(pack)[:5] == b"%PDF-"


def test_a_late_credit_already_in_the_ledger_is_flagged_too(world: Any) -> None:
    world.disputes.sources.load("l.csv", (
        b"txn_id,utr,customer_id,amount,status,posted_at,rail\n"
        b"P1,PT1,cust_asha,650.00,DEBIT,2026-12-20T10:00:00+05:30,upi_p2p\n"
        b"P2,PT1,cust_asha,650.00,REVERSAL,2026-12-23T10:00:00+05:30,upi_p2p"))
    settle(world, "PT1", "R", "2026-12-21")
    p = open_case(world, "PT1").pass_through
    assert p.breached and p.days_late == 2 and str(p.credited_on) == "2026-12-23"


@AT_THE_BENEFICIARY_BANK
def test_only_the_payers_bank_passes_money_on(world: Any) -> None:
    assert open_case(world, "UTR1001").pass_through is None
    assert open_case(world, "UTR1011").pass_through is None


def test_a_return_without_a_usable_date_is_credited_but_not_timed(world: Any) -> None:
    for utr, day in (("ND1", ""), ("ND2", "2026-12-01")):  # no date, and one before the payment
        world.disputes.sources.load(f"{utr}.csv", (
            "txn_id,utr,customer_id,amount,status,posted_at,rail\n"
            f"{utr},{utr},cust_asha,650.00,DEBIT,2026-12-24T10:00:00+05:30,upi_p2p").encode())
        settle(world, utr, "R", day)
        case = open_case(world, utr)
        assert case.recommendation.rule == "RA-7" and case.pass_through is None


# ---- para 4.3: only payments inside India ------------------------------------------------------------
@pytest.mark.parametrize("told_by", ["complaint", "ledger", "gateway"])
def test_an_international_payment_goes_to_a_person_without_a_clock(world: Any, told_by: str) -> None:
    from verita_gateway import DecisionRequest

    svc, ledger = world.disputes, told_by == "ledger"
    svc.sources.load("l.csv", (
        f"txn_id,utr,customer_id,amount,status,posted_at,rail{',international' if ledger else ''}\n"
        f"I1,635900000009,cust_asha,650.00,DEBIT,2026-12-10T10:00:00+05:30,atm{',Y' if ledger else ''}").encode())
    if told_by == "gateway":
        svc.sources.load("rz.jsonl", b'{"entity": "verita.razorpay.payments", "version": "1"}\n'
                         b'{"entity": "payment", "id": "pay_1", "amount": 65000, "currency": "INR", "status": "failed", '
                         b'"method": "card", "international": true, "acquirer_data": {"rrn": "635900000009"}}')
    case = svc.intake(Complaint(channel="app", reference="i", customer_id="cust_asha"), utr="635900000009",
                      rail=Rail.ATM, international=told_by == "complaint")
    settle(world, "635900000009", "N", "2026-12-11")
    case = svc.submit(case.case_id)
    assert case.international and case.deadline is None and case.pass_through is None
    assert case.status is CaseStatus.ESCALATED and "para 4.3" in case.recommendation.because
    assert case.recommendation.cites[0] == "para 4.3"
    for action, args, clause in (
            ("reverse_payment", {"rail": "atm", "amount_paise": 65000}, "DR-7"),
            ("pay_compensation", {"amount_rupees": 1000, "days_late": 10, "payee": "account_holder"}, "DC-5")):
        out = world.gateway.decide(DecisionRequest(
            tenant_id=TENANT, action=action, requested_by="maya@acme", context={"case": {"international": False}},
            args={"case_id": case.case_id, "utr": case.utr, **args}))
        assert out.token is None and out.decision.matched_clause == clause


def test_learning_that_a_payment_was_international_stops_an_approved_reversal(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1001").case_id)
    world.disputes.intake(Complaint(channel="branch", reference="b"), utr="UTR1001", rail=Rail.UPI_P2P,
                          international=True)
    world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="settlement R")
    assert world.gateway.get(TENANT, case.request_id).state is RequestState.BLOCKED
    assert world.dispute_ops.reversals == {}


# ---- on-us: both banks are us -----------------------------------------------------------------------
def on_us_case(world: Any, told: tuple[str, str] = ("", ""), files: tuple[str, str] = ("ACME", "ACME")) -> Any:
    world.disputes.sources.load("l.csv", (
        "txn_id,utr,customer_id,amount,status,posted_at,rail,originator_bank,beneficiary_bank\n"
        f"O1,ONUS1,cust_asha,650.00,DEBIT,2026-12-20T10:00:00+05:30,upi_p2p,{files[0]},{files[1]}").encode())
    settle(world, "ONUS1", "N", "2026-12-21")
    return world.disputes.intake(Complaint(channel="branch", reference="o", customer_id="cust_asha",
                                           originator_bank=told[0], beneficiary_bank=told[1]),
                                 utr="ONUS1", rail=Rail.UPI_P2P)


def test_an_on_us_payment_makes_us_both_banks(world: Any) -> None:
    svc = world.disputes
    case = on_us_case(world)
    assert case.on_us and case.our_role == "originator_bank" and case.deadline.ours
    svc.submit(case.case_id)
    done = svc.decide(case.case_id, by="maya@acme", accept=True, reason="both accounts are ours")
    assert [(c["payee"], c["amount_rupees"]) for c in world.dispute_ops.credits.values()] == [("beneficiary", 400)]
    assert done.reversal_reaches_customer  # so they are told it is in their account
    pack = build_pack(done, world.gateway, world.evidence)
    assert pack["case"]["on_us"] and pack["deadline"]["inferred"] is False and pack_pdf(pack)[:5] == b"%PDF-"


@pytest.mark.parametrize(("told", "files", "on_us"), [
    (("acme", " ACME"), ("", ""), True), (("", "ACME"), ("ACME", ""), True),  # each may know one end
    (("", ""), ("ACME", ""), False), (("", ""), ("", ""), False),  # one end unknown
    (("ACME", "OTHER"), ("ACME", "ACME"), False), (("ACME", "ACME"), ("ACME", "OTHER"), False),  # they disagree
    (("", ""), ("OTHER", "OTHER"), False)])
def test_on_us_needs_both_ends_and_no_contradiction(world: Any, told: Any, files: Any, on_us: bool) -> None:
    case = on_us_case(world, told, files)
    assert case.on_us is on_us
    assert case.recommendation.action is (Action.REVERSE if on_us else Action.RAISE_PARTNER)


def test_nothing_is_on_us_until_we_say_who_we_are(world: Any) -> None:
    world.disputes.institution = ""
    assert not on_us_case(world).on_us


def test_learning_that_the_other_bank_is_not_us_stops_an_approved_reversal(world: Any) -> None:
    case = world.disputes.submit(on_us_case(world).case_id)
    world.disputes.sources.load("sw.jsonl", b'{"utr": "ONUS1", "amount": "650.00", "resp_code": "U30", '
                                b'"ts": "2026-12-20T10:00:00+05:30", "beneficiary_bank": "OTHER"}')
    world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="ours")
    assert world.gateway.get(TENANT, case.request_id).state is RequestState.BLOCKED
    assert world.dispute_ops.reversals == world.dispute_ops.credits == {}

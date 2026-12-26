"""Dispute lifecycle: intake, governed actions, overrides, fresh checks, compensation, evidence packs."""

from __future__ import annotations

from typing import Any

import pytest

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
    assert rec.action is Action.REVERSE and rec.rule == "RA-1"
    assert rec.cites[:2] == ["DPCP-UPI-P2P", "RC-5"] and any("settlement_day.csv#" in c for c in rec.cites)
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


def test_late_reversal_pays_compensation_from_the_table(world: Any) -> None:
    case = world.disputes.submit(open_case(world, "UTR1011").case_id)  # 4 days past T+1
    done = world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="confirmed")
    credit = next(iter(world.dispute_ops.credits.values()))
    assert credit["amount_rupees"] == 400 == done.deadline.compensation_due
    comp = next(r for r in world.gateway.list_requests(TENANT) if r.request.action == "pay_compensation")
    assert comp.decision.matched_clause == "DC-9" and comp.state is RequestState.EXECUTED


def test_inflated_compensation_is_refused(world: Any) -> None:
    from verita_gateway import DecisionRequest

    case = world.disputes.decide(world.disputes.submit(open_case(world, "UTR1011").case_id).case_id,
                                 by="maya@acme", accept=True, reason="ok")
    out = world.gateway.decide(DecisionRequest(
        tenant_id=TENANT, action="pay_compensation", requested_by="dispute-engine",
        args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": 5000, "days_late": 50},
        context=world.disputes.facts(case, "dispute-engine")))
    assert out.token is None and out.decision.matched_clause == "DC-0"


def test_conflicts_and_unknown_references_go_to_people(world: Any) -> None:
    for utr in ("UTR1005", "UTR1006", "UTR1007"):
        case = world.disputes.submit(open_case(world, utr, ref=utr).case_id)
        assert case.status is CaseStatus.ESCALATED and case.request_id is None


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


def test_an_unclear_reversal_that_never_happened_can_be_submitted_again(world) -> None:  # type: ignore[no-untyped-def]
    case = unclear_reversal(world, False)
    world.gateway.reconcile(TENANT, case.request_id, happened=False, reviewer="neha@acme", reason="no posting")
    world.disputes.after_reconcile(case.request_id, happened=False, by="neha@acme")
    assert world.disputes.get(case.case_id).status is CaseStatus.RECOMMENDED
    again = world.disputes.submit(case.case_id)
    assert again.request_id != case.request_id
    world.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="second try")
    assert len(world.dispute_ops.reversals) == 1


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

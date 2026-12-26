"""Automatic cases are re-checked by people, and a slice that goes wrong is proposed for withdrawal."""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from typing import Any

import psycopg
import pytest

from sandbox import TENANT, build_world
from sandbox.disputes_data import synthetic_cases
from sandbox.simulated_model import SimulatedModel
from verita_disputes import (
    Action,
    AuditConfig,
    AuditError,
    AuditRecord,
    AuditSample,
    CaseStatus,
    Complaint,
    PostgresCaseStore,
    Rail,
)
from verita_disputes.audit import in_share
from verita_disputes.autonomy import SliceStats, promotion_candidate, slices, still_counts
from verita_gateway import load_policy_text

CLAUSE = "DR-A-UPIP2P-BENE-500"
DAY = date(2026, 12, 24)


def make_world(now: Any, **config: Any) -> Any:
    return build_world(SimulatedModel(), dispute_clock=now, audit=AuditConfig(**{"share": 1.0, **config}))


def promote(w: Any, tenant: str = TENANT) -> None:
    s = SliceStats("reverse_payment", "upi_p2p", "beneficiary_not_credited", "up to 500", samples=200, agreed=200,
                   reviewers={"maya@acme", "neha@acme"})
    active = w.gateway.policy(tenant, "reverse_payment")
    w.gateway.publish_policy(tenant, load_policy_text(promotion_candidate(active.source, s)), proposer="ravi@acme",
                             approver="neha@acme", reason="earned", replay_summary="replayed")


def run_cases(w: Any, n: int, *, start: int, amount: str = "400.00") -> list[Any]:
    out = []
    for utr in synthetic_cases(w.disputes.sources, n, base=DAY, start=start, amount=amount):
        case = w.disputes.intake(Complaint(channel="app", reference=utr, customer_id="cust_asha"), utr=utr,
                                 rail=Rail.UPI_P2P)
        out.append(w.disputes.submit(case.case_id))
    return out


@pytest.fixture
def now() -> Any:
    from conftest import NOW

    return lambda: NOW


def hook(w: Any) -> list[tuple[str, ...]]:
    seen: list[tuple[str, ...]] = []

    def propose(*args: str) -> str:
        seen.append(args)
        return f"pp_{len(seen)}"

    w.disputes.audit.propose_withdrawal = propose
    return seen


# ---- sampling --------------------------------------------------------------------------------
def test_sample_share_is_respected_over_a_thousand_cases(now: Any) -> None:
    w = make_world(now, share=0.05, always_above_paise=None)
    promote(w)
    audit = w.disputes.audit
    base = run_cases(w, 1, start=20000)[0]
    picked = sum(audit.consider(base.model_copy(update={"case_id": f"DSP-{i}"}), request_id=f"req_{i:020d}",
                                action="reverse_payment", clause=CLAUSE) is not None for i in range(1000))
    assert 30 <= picked <= 70  # 5% of 1,000, within three standard deviations
    assert not in_share("req_x", 0.0) and in_share("req_x", 1.0)


def test_every_case_above_the_amount_is_sampled(now: Any) -> None:
    w = make_world(now, share=0.0, always_above_paise=30_000)
    promote(w)
    run_cases(w, 2, start=21000, amount="300.00")  # exactly at the limit: not above it
    big = run_cases(w, 2, start=21100, amount="300.01")
    assert [s.case_id for s in w.disputes.audit.queue()] == [c.case_id for c in big]
    assert {s.because for s in w.disputes.audit.queue()} == {"amount"}


def test_decisions_a_person_made_are_not_sampled(now: Any) -> None:
    w = make_world(now)
    case = run_cases(w, 1, start=22000)[0]
    w.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="R")
    assert w.disputes.audit.queue() == []


# ---- reviewing -----------------------------------------------------------------------------------
def test_agreement_is_recorded_and_the_queue_empties(now: Any) -> None:
    w = make_world(now)
    promote(w)
    case = run_cases(w, 1, start=23000)[0]
    assert case.status is CaseStatus.RESOLVED
    (sample,) = w.disputes.audit.queue()
    rec = w.disputes.audit.review(sample.request_id, by="maya@acme", agree=True, reason="settlement shows R")
    assert rec.agreed and rec.clause == CLAUSE and rec.promotion == "1.2" and w.disputes.audit.queue() == []
    with pytest.raises(AuditError, match="isn't waiting"):
        w.disputes.audit.review(sample.request_id, by="kiran@acme", agree=False, alternative=Action.REJECT, reason="x")
    assert w.evidence.records(TENANT)[-1].kind == "autonomy_reviewed"
    (s,) = w.disputes.audit.stats()
    assert s.samples == 1 and w.disputes.store.shadow(TENANT) == []  # kept apart from shadow decisions


@pytest.mark.parametrize("person", ["neha@acme", "ravi@acme"])
def test_the_people_behind_the_promotion_cannot_review_its_cases(now: Any, person: str) -> None:
    w = make_world(now)
    promote(w)
    run_cases(w, 1, start=23100)
    (sample,) = w.disputes.audit.queue()
    with pytest.raises(AuditError, match="someone else"):
        w.disputes.audit.review(sample.request_id, by=person, agree=True, reason="fine")
    assert len(w.disputes.audit.queue()) == 1 and w.disputes.store.audits(TENANT) == []


def test_disagreeing_needs_a_direction_and_a_reason(now: Any) -> None:
    w = make_world(now)
    promote(w)
    run_cases(w, 1, start=23200)
    rid = w.disputes.audit.queue()[0].request_id
    for kw in ({"agree": False, "reason": "x"}, {"agree": False, "alternative": Action.REVERSE, "reason": "x"},
               {"agree": True, "reason": " "}):
        with pytest.raises(AuditError):
            w.disputes.audit.review(rid, by="maya@acme", **kw)


# ---- alarms -------------------------------------------------------------------------------------------
def test_one_costly_error_proposes_withdrawal_and_changes_nothing_by_itself(now: Any) -> None:
    w = make_world(now)
    promote(w)
    proposals = hook(w)
    run_cases(w, 1, start=24000)
    rid = w.disputes.audit.queue()[0].request_id
    w.disputes.audit.review(rid, by="maya@acme", agree=False, alternative=Action.REJECT, reason="bank confirmed credit")
    ((tenant, action, text, note, person),) = proposals
    assert (tenant, action, person) == (TENANT, "reverse_payment", "maya@acme") and "costly" in note
    assert CLAUSE not in [c.id for c in load_policy_text(text).policy.clauses]
    (health,) = w.disputes.audit.running()  # still active: withdrawal waits for a second admin
    assert health.alarm and health.costly_errors == 1
    assert w.gateway.killed(TENANT) == set()
    last = w.evidence.payloads(TENANT)[w.evidence.records(TENANT)[-1].seq]
    assert last["proposal"] == "pp_1" and last["kill_switch"] is False


def test_agreement_below_the_threshold_raises_an_alarm_only_with_enough_reviews(now: Any) -> None:
    w = make_world(now, window=5, min_reviews=5, min_agreement=0.8)
    promote(w)
    proposals = hook(w)
    run_cases(w, 7, start=24100)
    for i, s in enumerate(w.disputes.audit.queue()):
        agree = i not in (0, 5, 6)
        w.disputes.audit.review(s.request_id, by="maya@acme", agree=agree,
                                alternative=None if agree else Action.ESCALATE, reason="looked closer")
        # review 1: 0% but one review; 5: 80%; 6: the first miss has left the window, 80%; 7: 60%
        assert len(proposals) == (1 if i == 6 else 0), i


def test_kill_switch_is_used_only_when_configured(now: Any) -> None:
    w = make_world(now, kill_on_alarm=True)
    promote(w)
    w.disputes.audit.propose_withdrawal = lambda *_: 1 / 0  # the proposal failing must not stop the kill switch
    run_cases(w, 1, start=24200)
    rid = w.disputes.audit.queue()[0].request_id
    w.disputes.audit.review(rid, by="maya@acme", agree=False, alternative=Action.REJECT, reason="credited")
    assert w.gateway.killed(TENANT) == {"reverse_payment"}
    kinds = [r.kind for r in w.evidence.records(TENANT)]
    assert kinds[-3:] == ["autonomy_reviewed", "kill_switch_on", "autonomy_alarm"]
    alarm = w.evidence.payloads(TENANT)[w.evidence.records(TENANT)[-1].seq]
    assert alarm["kill_switch"] is True and alarm["error"] == "ZeroDivisionError"
    assert run_cases(w, 1, start=24300)[0].status is CaseStatus.ESCALATED


def test_a_costly_error_makes_the_slice_earn_autonomy_again(now: Any) -> None:
    from verita_disputes import ShadowRecord

    t0 = now()
    base = {"case_id": "c", "rail": "upi_p2p", "scenario": "beneficiary_not_credited", "band": "up to 500",
            "recommended": "reverse_payment", "decided_by": "maya@acme", "reason": "r"}
    shadow = [ShadowRecord(**base, decided="reverse_payment", at=(t0 + timedelta(days=d)).isoformat())
              for d in (0, 1, 3)]
    audit = AuditRecord(**base, decided="reject_dispute", at=(t0 + timedelta(days=2)).isoformat(), request_id="r",
                        clause=CLAUSE, promotion="1.1", because="share")
    (s,) = slices(still_counts(shadow, [audit]))
    assert s.samples == 1
    assert len(still_counts(shadow, [audit.model_copy(update={"decided": "escalate_to_team"})])) == 3


@pytest.mark.parametrize("bad", [{"share": 1.5}, {"share": -0.1}, {"window": 5, "min_reviews": 6}])
def test_bad_settings_are_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        AuditConfig(**bad)


# ---- Postgres ---------------------------------------------------------------------------------------------
def test_audit_table_is_isolated_and_append_only_on_postgres(now: Any) -> None:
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
    tenant, other = f"t_{uuid.uuid4().hex[:8]}", f"t_{uuid.uuid4().hex[:8]}"
    store = PostgresCaseStore(app)
    sample = AuditSample(request_id="r1", case_id="c", rail="upi_p2p", scenario="s", band="b",
                         recommended="reverse_payment", clause=CLAUSE, promotion="1.1", because="share", at="t")
    store.add_audit_sample(tenant, sample)
    record = AuditRecord(**sample.model_dump(), decided="reject_dispute", decided_by="maya@acme", reason="r")
    assert store.add_audit(tenant, record)
    assert not store.add_audit(tenant, record.model_copy(update={"decided": "reverse_payment"}))  # first one stands
    assert store.audit_samples(tenant) == [sample] and store.audits(tenant) == [record]
    assert store.audit_samples(other) == [] and store.audits(other) == []
    with psycopg.connect(app) as conn:
        conn.execute("SELECT set_config('verita.tenant_id', %s, false)", (other,))
        assert conn.execute("SELECT count(*) FROM dispute_audit WHERE tenant_id = %s", (tenant,)).fetchone() == (0,)
        conn.commit()
        for sql in ("UPDATE dispute_audit SET kind = 'sample'", "DELETE FROM dispute_audit"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
            conn.rollback()
        conn.execute("SELECT set_config('verita.tenant_id', %s, false)", (other,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # row-level security: can't write for others
            conn.execute("INSERT INTO dispute_audit (tenant_id, kind, request_id, doc) VALUES (%s, 'sample', 'x', '{}')",
                         (tenant,))
        conn.rollback()

    w = build_world(SimulatedModel(), tenant=tenant, pg_dsn=app, dispute_clock=now, audit=AuditConfig(share=1.0))
    promote(w, tenant)
    run_cases(w, 1, start=25000)
    again = build_world(SimulatedModel(), tenant=tenant, pg_dsn=app, reuse=w, dispute_clock=now)
    (waiting,) = again.disputes.audit.queue()  # survives a restart
    assert again.disputes.audit.barred(waiting, "neha@acme")
    assert again.disputes.audit.review(waiting.request_id, by="maya@acme", agree=True, reason="ok").promotion == "1.2"

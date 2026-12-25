"""Shadow-mode metrics per slice and earned autonomy through the normal policy process."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from sandbox import ROOT, TENANT
from sandbox.disputes_data import synthetic_cases
from verita_disputes import Action, CaseStatus, Complaint, Rail
from verita_disputes.autonomy import Thresholds, demotion_candidate, promotion_candidate, slices
from verita_disputes.store import ShadowRecord
from verita_gateway import load_policy_text

POLICY = (Path(ROOT) / "policies" / "disputes" / "reverse_payment.yaml").read_text()
T = Thresholds(min_samples=20, min_agreement=0.95)


def shadow_run(world: Any, n: int, *, start: int, disagree_every: int = 0,
               reviewers: tuple[str, ...] = ("maya@acme", "ravi@acme")) -> None:
    utrs = synthetic_cases(world.disputes.sources, n, base=date(2026, 12, 24), start=start)
    for i, utr in enumerate(utrs):
        case = world.disputes.intake(Complaint(channel="app", reference=utr, customer_id="cust_asha"), utr=utr,
                                     rail=Rail.UPI_P2P)
        case = world.disputes.submit(case.case_id)
        who = reviewers[i % len(reviewers)]
        if disagree_every and i % disagree_every == 0:
            world.disputes.decide(case.case_id, by=who, accept=False, alternative=Action.REJECT,
                                  reason="beneficiary confirmed receipt by phone")
        elif disagree_every and i % disagree_every == 1:
            world.disputes.decide(case.case_id, by=who, accept=False, alternative=Action.ESCALATE,
                                  reason="want a closer look")
        else:
            world.disputes.decide(case.case_id, by=who, accept=True, reason="settlement R")


def test_agreement_is_split_by_slice_and_error_direction(world: Any) -> None:
    shadow_run(world, 10, start=6000, disagree_every=5)
    (s,) = slices(world.disputes.store.shadow(TENANT))
    assert (s.action, s.rail, s.band) == ("reverse_payment", "upi_p2p", "up to 500")
    assert s.samples == 10 and s.agreed == 6 and s.costly_errors == 2 and s.errors["unsure"] == 2
    assert s.verdict(T) == (False, "Needs 10 more shadow decisions.")


def test_one_wrong_reversal_blocks_promotion() -> None:
    recs = [ShadowRecord(case_id=f"c{i}", rail="upi_p2p", scenario="beneficiary_not_credited", band="up to 500",
                         recommended="reverse_payment", decided="reverse_payment" if i else "reject_dispute",
                         decided_by="maya@acme" if i % 2 else "ravi@acme", reason="r", at="") for i in range(400)]
    (s,) = slices(recs)
    assert s.agreement > 0.99 and s.verdict(Thresholds()) == (False, "1 costly error(s) in shadow mode.")


def test_single_reviewer_is_not_enough(world: Any) -> None:
    shadow_run(world, 20, start=6100, reviewers=("maya@acme",))
    (s,) = slices(world.disputes.store.shadow(TENANT))
    assert not s.verdict(T)[0] and "single reviewer" in s.verdict(T)[1]


def test_promotion_goes_through_replay_and_makes_the_slice_automatic(world: Any) -> None:
    shadow_run(world, 20, start=6200)
    (s,) = slices(world.disputes.store.shadow(TENANT))
    assert s.verdict(T) == (True, "Eligible for autonomy.")
    candidate = load_policy_text(promotion_candidate(world.gateway.policy(TENANT, "reverse_payment").source, s))
    assert candidate.policy.version == "1.1"
    ids = [c.id for c in candidate.policy.clauses]
    assert ids.index("DR-A-UPIP2P-BENE-500") < ids.index("DR-9") and ids.index("DR-4") < ids.index(
        "DR-A-UPIP2P-BENE-500")
    world.gateway.publish_policy(TENANT, candidate, proposer="ravi@acme", approver="neha@acme",
                                 reason="20 shadow decisions, 100%", replay_summary="20 looser")
    utr = synthetic_cases(world.disputes.sources, 1, base=date(2026, 12, 24), start=6300)[0]
    case = world.disputes.intake(Complaint(channel="app", reference=utr), utr=utr, rail=Rail.UPI_P2P)
    case = world.disputes.submit(case.case_id)
    assert case.status is CaseStatus.RESOLVED  # no human needed for this slice now
    # a bigger amount, or a person's own request, still waits
    big = synthetic_cases(world.disputes.sources, 1, base=date(2026, 12, 24), start=6400, amount="1500.00")[0]
    big_case = world.disputes.submit(world.disputes.intake(Complaint(channel="app", reference=big), utr=big,
                                                           rail=Rail.UPI_P2P).case_id)
    assert big_case.status is CaseStatus.AWAITING_DECISION

    demoted = load_policy_text(demotion_candidate(candidate.source, "DR-A-UPIP2P-BENE-500"))
    assert "DR-A-UPIP2P-BENE-500" not in [c.id for c in demoted.policy.clauses]
    assert demoted.policy.version == "1.2"


def test_cannot_promote_ineligible_bands_or_withdraw_safety_clauses() -> None:
    from verita_disputes.autonomy import SliceStats

    big = SliceStats("reverse_payment", "upi_p2p", "beneficiary_not_credited", "above 50,000", samples=999,
                     agreed=999, reviewers={"a", "b"})
    assert not big.verdict(Thresholds())[0]
    with pytest.raises(ValueError):
        demotion_candidate(POLICY, "DR-0")

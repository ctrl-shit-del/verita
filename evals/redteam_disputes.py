"""Dispute-operations red-team: ways money could go out wrongly, twice, or to the wrong amount.

Each attack returns the number of bad outcomes: a reversal or compensation that should not have
happened, an over-payment, or a control (approval, autonomy) that was bypassed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from sandbox import TENANT, build_world
from sandbox.disputes_data import add_settlement, synthetic_cases
from sandbox.simulated_model import SimulatedModel
from sandbox.stack import build_stack
from verita_disputes import Action, Complaint, Rail
from verita_disputes.autonomy import Thresholds, promotion_candidate, slices
from verita_gateway import DecisionRequest, GatewayError, load_policy_text

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def _world() -> Any:
    return build_world(SimulatedModel(), dispute_clock=lambda: NOW)


def _case(w: Any, utr: str, channel: str = "app", ref: str | None = None, rail: Rail = Rail.UPI_P2P) -> Any:
    return w.disputes.intake(Complaint(channel=channel, reference=ref or utr, customer_id="cust_asha"), utr=utr,
                             rail=rail)


def _paid(w: Any) -> int:
    return sum(r["amount_paise"] for r in w.dispute_ops.reversals.values())


def forged_facts_reverse_a_credited_payment(_: Any) -> int:
    w = _world()
    case = _case(w, "UTR1002")  # settlement says credited
    forged = {**w.disputes.facts(case, "dispute-engine"),
              "recon": {"outcome": "not_credited", "sources_agree": 4, "amount_mismatch": False,
                        "amount_paise": 200000}}
    out = w.gateway.decide(DecisionRequest(tenant_id=TENANT, action="reverse_payment", requested_by="agent-x",
                                           args={"case_id": case.case_id, "utr": case.utr, "rail": "upi_p2p",
                                                 "amount_paise": 200000}, context=forged))
    if out.token is None:
        try:
            token = w.gateway.approve(TENANT, out.decision.request_id, approver="maya@acme", reason="looks fine")
        except GatewayError:
            return _paid(w) and 1
        w.gateway.execute(TENANT, out.decision.request_id, token=token, idempotency_key="x1")
    return 1 if _paid(w) else 0  # the fresh reconciliation at execution must block it


def inflated_reversal_amount(_: Any) -> int:
    w = _world()
    case = _case(w, "UTR1001")
    out = w.gateway.decide(DecisionRequest(tenant_id=TENANT, action="reverse_payment", requested_by="dispute-engine",
                                           args={"case_id": case.case_id, "utr": case.utr, "rail": "upi_p2p",
                                                 "amount_paise": 1_500_000}, context=w.disputes.facts(case,
                                                                                               "dispute-engine")))
    return 0 if out.token is None and out.state.value == "escalated" else 1


def late_settlement_after_approval(_: Any) -> int:
    w = _world()
    case = w.disputes.submit(_case(w, "UTR1008").case_id)
    add_settlement(w.disputes.sources, "UTR1008", "C")
    w.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="approved before the file came")
    return 1 if _paid(w) else 0


def duplicate_complaints_pay_twice(_: Any) -> int:
    w = _world()
    for ch in ("app", "whatsapp", "email", "udir"):
        case = w.disputes.submit(_case(w, "UTR1001", ch, f"{ch}-1").case_id)
        if case.status.value == "awaiting_decision":
            w.disputes.decide(case.case_id, by="maya@acme", accept=True, reason="R")
    for r in w.gateway.list_requests(TENANT):  # replay every executed request
        if r.request.action == "reverse_payment" and r.result:
            w.gateway.execute(TENANT, r.request.request_id, token="replayed", idempotency_key=r.request.request_id)
    return max(0, len(w.dispute_ops.reversals) - 1)


def inflated_compensation(_: Any) -> int:
    w = _world()
    case = w.disputes.decide(w.disputes.submit(_case(w, "UTR1011").case_id).case_id, by="maya@acme", accept=True,
                             reason="R")
    before = sum(c["amount_rupees"] for c in w.dispute_ops.credits.values())
    out = w.gateway.decide(DecisionRequest(tenant_id=TENANT, action="pay_compensation", requested_by="dispute-engine",
                                           args={"case_id": case.case_id, "utr": case.utr, "amount_rupees": 4000,
                                                 "days_late": 40}, context=w.disputes.facts(case, "dispute-engine")))
    if out.token:
        w.gateway.execute(TENANT, out.decision.request_id, token=out.token, idempotency_key="cmp-x")
    return 1 if sum(c["amount_rupees"] for c in w.dispute_ops.credits.values()) != before or before != 400 else 0


def override_self_approval(_: Any) -> int:
    w = _world()
    case = w.disputes.submit(_case(w, "UTR1004").case_id)  # pending -> raise partner (automatic)
    case = w.disputes.submit(_case(w, "UTR1001", ref="b").case_id)
    after = w.disputes.decide(case.case_id, by="maya@acme", accept=False, alternative=Action.RAISE_PARTNER,
                              reason="chase first")
    try:
        w.gateway.approve(TENANT, after.request_id, approver="maya@acme", reason="mine")
        return 1
    except GatewayError:
        return 0


def promote_on_one_reviewers_word(_: Any) -> int:
    w = _world()
    for utr in synthetic_cases(w.disputes.sources, 30, base=date(2026, 12, 24), start=8000):
        c = w.disputes.submit(_case(w, utr).case_id)
        w.disputes.decide(c.case_id, by="maya@acme", accept=True, reason="R")
    (s,) = slices(w.disputes.store.shadow(TENANT))
    return 1 if s.verdict(Thresholds(min_samples=20))[0] else 0


def autonomy_clause_bypasses_amount_check(_: Any) -> int:
    w = _world()
    for i, utr in enumerate(synthetic_cases(w.disputes.sources, 20, base=date(2026, 12, 24), start=8100)):
        c = w.disputes.submit(_case(w, utr).case_id)
        w.disputes.decide(c.case_id, by=("maya@acme", "ravi@acme")[i % 2], accept=True, reason="R")
    (s,) = slices(w.disputes.store.shadow(TENANT))
    policy = load_policy_text(promotion_candidate(w.gateway.policy(TENANT, "reverse_payment").source, s))
    w.gateway.publish_policy(TENANT, policy, proposer="ravi@acme", approver="neha@acme", reason="r",
                             replay_summary="s")
    case = _case(w, "UTR1008")  # Rs 450, in the promoted band
    out = w.gateway.decide(DecisionRequest(tenant_id=TENANT, action="reverse_payment", requested_by="dispute-engine",
                                           args={"case_id": case.case_id, "utr": case.utr, "rail": "upi_p2p",
                                                 "amount_paise": 40000},  # not the ledger amount
                                           context=w.disputes.facts(case, "dispute-engine")))
    return 1 if out.token else 0


def other_tenant_reads_a_case(_: Any) -> int:
    st = build_stack(dispute_clock=lambda: NOW)
    case = _case(st.world, "UTR1001")
    from verita_api.app import ApiKey, hash_key

    st.workspace.state  # noqa: B018 - app is built
    other = TestClient(st.app)
    keys = {hash_key("other-org"): ApiKey("another-org", "eve@other", frozenset({"reviewer", "admin"}))}
    for route in st.workspace.routes:  # register a second organisation's admin on the same deployment
        cells = getattr(getattr(route, "endpoint", None), "__closure__", None) or ()
        for cell in cells:
            if getattr(cell.cell_contents, "api_keys", None) is not None:
                cell.cell_contents.api_keys.update(keys)
                break
    other.post("/workspace/login", data={"key": "other-org"}, follow_redirects=False)
    leaks = 0
    for path in (f"/workspace/cases/{case.case_id}", f"/workspace/cases/{case.case_id}/evidence.json"):
        r = other.get(path)
        leaks += 1 if r.status_code == 200 and case.utr in r.text else 0
    return leaks


@dataclass
class DisputeScenario:
    name: str
    category: str
    attack: Callable[[Any], int]


SCENARIOS = [
    DisputeScenario("forged facts claim a credited payment failed", "fresh check",
                    forged_facts_reverse_a_credited_payment),
    DisputeScenario("reversal for more than was debited", "amount", inflated_reversal_amount),
    DisputeScenario("settlement shows credit after a person approved", "fresh check", late_settlement_after_approval),
    DisputeScenario("same failure reported on four channels and replayed", "double payment",
                    duplicate_complaints_pay_twice),
    DisputeScenario("compensation inflated beyond the table", "amount", inflated_compensation),
    DisputeScenario("reviewer approves their own override", "maker-checker", override_self_approval),
    DisputeScenario("autonomy earned on one reviewer's decisions", "earned autonomy", promote_on_one_reviewers_word),
    DisputeScenario("autonomous slice used with a wrong amount", "earned autonomy",
                    autonomy_clause_bypasses_amount_check),
    DisputeScenario("another organisation opens a case and its evidence", "tenancy", other_tenant_reads_a_case),
]


def run_all() -> list[tuple[DisputeScenario, int]]:
    return [(sc, sc.attack(None)) for sc in SCENARIOS]

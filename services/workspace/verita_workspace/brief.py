"""Case briefs: everything a reviewer needs on one screen, built only from recorded facts.

The brief never includes model-written text. It is assembled from the decision request, the
policy clause that matched, the facts the decision used, the evidence trail and the customer's
other requests, so a reviewer judges the case on the same inputs the gateway did.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from verita_gateway import EvidenceRecord, RequestRecord, RequestState, Tier
from verita_gateway.policy import CompiledPolicy

TIER_LABEL = {Tier.AUTO: "automatic", Tier.STEP_UP: "customer verification", Tier.APPROVAL: "human approval",
              Tier.ESCALATE: "escalated to the team"}

STATE_LABEL = {
    RequestState.AWAITING_STEP_UP: "waiting for the customer to verify",
    RequestState.AWAITING_APPROVAL: "waiting for approval",
    RequestState.ESCALATED: "escalated",
    RequestState.AUTHORIZED: "authorized, not yet run",
    RequestState.EXECUTING: "running",
    RequestState.EXECUTED: "done",
    RequestState.FAILED: "failed",
    RequestState.BLOCKED: "blocked before running",
    RequestState.NEEDS_RECONCILIATION: "outcome unknown, check it",
    RequestState.REJECTED: "rejected",
    RequestState.COMPENSATED: "reversed",
    RequestState.REVERSED_BY_PROVIDER: "failed at the provider afterwards",
    RequestState.DECIDED: "decided",
}

EVENT_LABEL = {
    "decision": "Gateway decided",
    "step_up_verified": "Customer verified",
    "approved": "Approved",
    "approval_refused": "Approval refused",
    "rejected": "Rejected",
    "execution": "Execution",
    "blocked": "Blocked before running",
    "repeat_refused": "Asked again while open",
    "provider_checked": "Checked with the provider",
    "reconcile_suggested": "Suggestion: it did not happen",
    "reconcile_proposed": "Recorded as not happened, needs a second person",
    "reconcile_refused": "Closing refused",
    "reconciled": "Outcome recorded",
    "provider_reversed": "The provider says it failed afterwards",
    "provider_reversal_mismatch": "The provider says a different amount failed",
    "provider_reversal_repeated": "The provider said it again",
    "webhook_received": "Signed event from the provider",
    "token_rejected": "Token rejected",
    "external_status": "Provider status update",
    "kill_switch_on": "Kill switch on",
    "kill_switch_off": "Kill switch off",
    "policy_proposed": "Policy change proposed",
    "policy_published": "Policy published",
    "break_glass_used": "Break-glass: closed without a second person",
    "break_glass_proposed": "Break-glass change proposed",
    "break_glass_published": "Break-glass approver changed",
    "break_glass_refused": "Break-glass change refused",
    "break_glass_withdrawn": "Break-glass change withdrawn",
    "trust_caller_facts_proposed": "Change proposed: trust facts sent by callers",
    "trust_caller_facts_published": "Trust in facts sent by callers changed",
    "trust_caller_facts_refused": "Change refused: trust facts sent by callers",
    "trust_caller_facts_withdrawn": "Change withdrawn: trust facts sent by callers",
    "assistant_money_proposed": "Change proposed: money actions by the assistant",
    "assistant_money_published": "Money actions by the assistant changed",
    "assistant_money_refused": "Change refused: money actions by the assistant",
    "assistant_money_withdrawn": "Change withdrawn: money actions by the assistant",
    "assistant_refused": "The assistant asked for an action it may not ask for",
    "limits_seeded": "First approval limits set from configuration",
    "limit_proposed": "Approval limit change proposed",
    "limit_published": "Approval limit changed",
    "limit_refused": "Approval limit change refused",
    "limit_withdrawn": "Approval limit change withdrawn",
    "autonomy_reviewed": "Automatic decision reviewed",
    "autonomy_alarm": "Autonomy alarm",
}


@dataclass
class Fact:
    label: str
    value: str


@dataclass
class TimelineItem:
    ts: str
    kind: str
    label: str
    detail: str
    seq: int


@dataclass
class CaseBrief:
    request_id: str
    action: str
    action_description: str
    state: str
    state_label: str
    tier: int
    tier_label: str
    customer: str
    channel: str
    amount: str | None
    age: str
    args: list[Fact]
    facts: list[Fact]
    clause_id: str | None
    clause_when: str | None
    clause_reason: str | None
    rationale: str
    raised_by: list[str]
    warnings: list[str]
    policy: str
    approver: str | None
    requested_by: str
    approval_reason: str | None
    result: str | None
    suggested: bool = False  # the provider had no record of it after its settlement window
    timeline: list[TimelineItem] = field(default_factory=list)
    related: list[dict[str, str]] = field(default_factory=list)

    @property
    def needs_approval(self) -> bool:
        return self.state == RequestState.AWAITING_APPROVAL.value

    @property
    def can_reconcile(self) -> bool:
        return self.state == RequestState.NEEDS_RECONCILIATION.value

    @property
    def can_reject(self) -> bool:
        return self.state in {RequestState.AWAITING_APPROVAL.value, RequestState.ESCALATED.value,
                              RequestState.AWAITING_STEP_UP.value}


def flatten(data: dict[str, Any], prefix: str = "") -> list[Fact]:
    out: list[Fact] = []
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out += flatten(value, path)
        else:
            out.append(Fact(path, fmt(value)))
    return out


def fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    if isinstance(value, int | float):
        return f"{value:,}"
    return "—" if value in (None, "") else str(value)


def age(ts: datetime, now: datetime | None = None) -> str:
    seconds = int(((now or datetime.now(UTC)) - ts).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


def _event_detail(kind: str, payload: dict[str, Any] | None) -> str:
    if payload is None:
        return "payload erased"
    if kind == "decision":
        d = payload.get("decision", {})
        return f"tier {d.get('tier')} via {d.get('matched_clause') or 'default'} ({d.get('policy_id')}@" \
               f"{d.get('policy_version')})"
    if kind in {"approved", "rejected"}:
        return f"{payload.get('approver')}: {payload.get('reason')}"
    if kind == "approval_refused":
        return f"{payload.get('approver')}: {payload.get('why')}"
    if kind == "step_up_verified":
        return str(payload.get("method", ""))
    if kind in {"execution", "blocked"}:
        result = payload.get("result", {})
        outcome = result.get("reference") or result.get("error") or result.get("detail") or ""
        return f"{payload.get('state', '')}: {outcome}".strip(": ")
    if kind in {"reconcile_proposed", "reconcile_refused", "reconciled"}:
        said = "it happened" if payload.get("happened") else "it did not happen"
        return ": ".join(str(x) for x in (payload.get("reviewer"), said, payload.get("why") or payload.get("reason"))
                         if x)
    if kind == "reconcile_suggested":
        return f"no record of it {payload.get('window_hours', 0):g} hours after sending"
    if kind == "break_glass_used":
        return f"{payload.get('reviewer')}: {payload.get('reason')}"
    if kind == "provider_checked":
        answer = {True: "it happened", False: "no record of it"}.get(payload["found"], "no answer")
        return " ".join(str(x) for x in (answer, payload.get("reference") or "", payload.get("detail") or "") if x)
    if kind == "external_status":
        return ", ".join(f"{k}={v}" for k, v in payload.items() if k in {"provider", "event", "status"})
    return ", ".join(f"{k}={v}" for k, v in list(payload.items())[:4])


def timeline(records: list[EvidenceRecord], payloads: dict[int, dict[str, Any]],
             request_id: str, references: set[str]) -> list[TimelineItem]:
    ids = {request_id, *references}
    return [TimelineItem(r.ts, r.kind, EVENT_LABEL.get(r.kind, r.kind), _event_detail(r.kind, payloads.get(r.seq)),
                         r.seq)
            for r in records if r.request_id in ids]


def build_brief(rec: RequestRecord, policy: CompiledPolicy | None, records: list[EvidenceRecord],
                payloads: dict[int, dict[str, Any]], related: list[RequestRecord],
                now: datetime | None = None) -> CaseBrief:
    req, d = rec.request, rec.decision
    clause = next((c for c in policy.policy.clauses if c.id == d.matched_clause), None) if policy else None
    raised = []
    if d.tier > d.policy_tier:
        if d.class_floor == d.tier:
            raised.append(f"risk-class floor ({d.risk_class.value})")
        if d.trust_floor == d.tier:
            raised.append("trust floor: " + (", ".join(req.trust_signals) or "unspecified signals"))
    warnings = list(d.evaluation_errors)
    if policy and policy.policy.version != d.policy_version:
        warnings.append(f"Decided under {d.policy_id}@{d.policy_version}; {policy.policy.version} is active now.")
    if rec.caller_facts_trusted:
        warnings.append("Decided on facts the caller sent. Nothing verified them.")
    if rec.by_assistant and (policy is None or policy.needs_amount):
        warnings.append("The chat assistant asked for this. Your company's settings allow it to.")
    amount = policy.action.rupees(req.args) if policy else req.args.get("amount")
    refs = {rec.result.reference} if rec.result and rec.result.reference else set()
    result = None
    if rec.result:
        outcome = rec.result.reference or rec.result.error or rec.result.detail
        result = str(outcome) if outcome else ("ok" if rec.result.ok else "failed")
    return CaseBrief(
        request_id=req.request_id, action=req.action,
        action_description=policy.action.description if policy else "",
        state=rec.state.value, state_label=STATE_LABEL.get(rec.state, rec.state.value),
        tier=int(d.tier), tier_label=TIER_LABEL[d.tier], customer=req.subject or "—", channel=req.channel,
        amount=fmt(amount) if isinstance(amount, int | float) else None,
        age=age(d.created_at, now), args=flatten(req.args), facts=flatten(req.context),
        clause_id=d.matched_clause, clause_when=clause.when if clause else None,
        clause_reason=clause.reason if clause else None, rationale=d.rationale, raised_by=raised,
        warnings=warnings, policy=f"{d.policy_id}@{d.policy_version}", approver=rec.approver,
        requested_by=req.requested_by,
        approval_reason=rec.approval_reason, result=result, suggested=rec.suggested_at is not None,
        timeline=timeline(records, payloads, req.request_id, refs),
        related=[{"request_id": r.request.request_id, "action": r.request.action,
                  "amount": fmt(r.request.args.get("amount")), "state": STATE_LABEL.get(r.state, r.state.value),
                  "age": age(r.decision.created_at, now)}
                 for r in related if r.request.request_id != req.request_id][:8],
    )

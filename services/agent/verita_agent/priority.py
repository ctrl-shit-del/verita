"""Prioritization: the model extracts signals, a transparent formula decides.

score = sum(weight * signal), signals in [0, 1], weights tunable per tenant.
P1 >= 0.75 > P2 >= 0.50 > P3 >= 0.25 > P4.

Hard rules always win: legal threats, safety, security and suspected fraud are P1.
Fairness guard: customer value can raise priority but money-at-risk, security and safety
issues never drop below P2, whatever the customer's value.
"""

from __future__ import annotations

from dataclasses import dataclass, field

HARD_P1_FLAGS = {"legal_threat", "safety", "security", "fraud"}
FLOOR_P2_FLAGS = {"money_at_risk", "security", "safety"}

DEFAULT_WEIGHTS = {"urgency": 0.30, "impact": 0.25, "frustration": 0.15, "customer_value": 0.15, "repeat_contact": 0.15}

_WORDS = {
    "urgency": "urgent",
    "impact": "high impact",
    "frustration": "customer frustrated",
    "customer_value": "high-value customer",
    "repeat_contact": "repeat contact",
}
_FLAG_WORDS = {
    "legal_threat": "legal threat",
    "safety": "safety issue",
    "security": "security issue",
    "fraud": "suspected fraud",
    "money_at_risk": "money at risk",
}


@dataclass
class Signals:
    urgency: float = 0.0  # from the model
    impact: float = 0.0  # from the model and records
    frustration: float = 0.0  # from the model
    customer_value: float = 0.0  # from the customer directory, never from the model
    repeat_contacts: int = 0  # from helpdesk history, never from the model
    sla_minutes_left: float | None = None
    flags: set[str] = field(default_factory=set)


@dataclass
class PriorityResult:
    priority: int  # 1..4
    score: float
    reasons: list[str]


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def prioritize(s: Signals, weights: dict[str, float] | None = None) -> PriorityResult:
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    values = {
        "urgency": _clamp(s.urgency),
        "impact": _clamp(s.impact),
        "frustration": _clamp(s.frustration),
        "customer_value": _clamp(s.customer_value),
        "repeat_contact": _clamp(s.repeat_contacts / 3),
    }
    contributions = {k: w[k] * v for k, v in values.items()}
    score = round(sum(contributions.values()), 3)
    priority = 1 if score >= 0.75 else 2 if score >= 0.5 else 3 if score >= 0.25 else 4

    reasons = [_FLAG_WORDS[f] for f in sorted(s.flags) if f in _FLAG_WORDS]
    reasons += [_WORDS[k] for k, c in sorted(contributions.items(), key=lambda kv: -kv[1]) if c >= 0.05][:3]

    if s.flags & HARD_P1_FLAGS:
        priority = 1
    elif s.flags & FLOOR_P2_FLAGS:
        priority = min(priority, 2)
    if s.sla_minutes_left is not None and s.sla_minutes_left < 60 and priority > 1:
        priority -= 1
        reasons.append(f"SLA breaches in {max(0, int(s.sla_minutes_left))} min")
    if s.repeat_contacts >= 2 and f"contact #{s.repeat_contacts + 1}" not in reasons:
        reasons.append(f"contact #{s.repeat_contacts + 1} on this issue")
    return PriorityResult(priority=priority, score=score, reasons=list(dict.fromkeys(reasons))[:4])

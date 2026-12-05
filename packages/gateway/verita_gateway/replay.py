"""Policy replay: what would a candidate policy have decided on real past requests?

Every decision's evidence record holds the arguments and the facts it was decided on, so a
candidate policy can be evaluated against exactly the same inputs. The report shows which
decisions flip, in which direction, how much money would newly execute without a human,
and how the changes fall across segments (for fairness review).

Decisions whose payload was erased (privacy deletion) cannot be replayed and are counted.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .models import CLASS_FLOORS, EvidenceRecord, Tier
from .policy import CompiledPolicy
from .tiers import combine


@dataclass(frozen=True)
class ReplayCase:
    request_id: str
    action: str
    args: dict[str, Any]
    context: dict[str, Any]
    channel: str
    trust_floor: Tier
    original_tier: Tier
    original_clause: str | None
    original_version: str


@dataclass(frozen=True)
class ReplayRow:
    case: ReplayCase
    new_tier: Tier
    new_clause: str | None

    @property
    def direction(self) -> str:
        if self.new_tier < self.case.original_tier:
            return "looser"
        if self.new_tier > self.case.original_tier:
            return "stricter"
        return "same"


@dataclass
class ReplayReport:
    policy_id: str
    candidate_version: str
    total: int
    skipped_erased: int
    rows: list[ReplayRow] = field(default_factory=list)
    newly_automatic_amount: float = 0.0
    newly_automatic_count: int = 0
    segments: dict[str, dict[str, Counter[str]]] = field(default_factory=dict)

    @property
    def changed(self) -> list[ReplayRow]:
        return [r for r in self.rows if r.direction != "same"]

    @property
    def looser(self) -> int:
        return sum(1 for r in self.rows if r.direction == "looser")

    @property
    def stricter(self) -> int:
        return sum(1 for r in self.rows if r.direction == "stricter")

    def summary(self) -> str:
        return (f"{self.policy_id}@{self.candidate_version}: {self.total} past decisions replayed, "
                f"{len(self.changed)} change ({self.looser} looser, {self.stricter} stricter); "
                f"{self.newly_automatic_count} would newly run without a human, "
                f"total {self.newly_automatic_amount:,.2f}"
                + (f"; {self.skipped_erased} skipped (payload erased)" if self.skipped_erased else ""))


def cases_from_evidence(records: list[EvidenceRecord], payloads: dict[int, dict[str, Any]],
                        action: str) -> tuple[list[ReplayCase], int]:
    cases: list[ReplayCase] = []
    erased = 0
    for rec in records:
        if rec.kind != "decision":
            continue
        body = payloads.get(rec.seq)
        if body is None:
            erased += 1
            continue
        d = body.get("decision", {})
        if d.get("action") != action or "context" not in body:
            continue
        cases.append(ReplayCase(
            request_id=rec.request_id, action=action, args=body.get("args", {}), context=body["context"],
            channel=str(body.get("channel", "")), trust_floor=Tier(int(d.get("trust_floor", 0))),
            original_tier=Tier(int(d["tier"])), original_clause=d.get("matched_clause"),
            original_version=str(d.get("policy_version", "")),
        ))
    return cases, erased


def _lookup(context: dict[str, Any], path: str) -> str:
    cur: Any = context
    for part in path.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return "unknown" if cur is None else str(cur)


def replay(candidate: CompiledPolicy, cases: list[ReplayCase], *, skipped_erased: int = 0,
           amount_arg: str = "amount", segment_by: list[str] | None = None) -> ReplayReport:
    floor = CLASS_FLOORS[candidate.action.risk_class]
    report = ReplayReport(policy_id=candidate.policy.id, candidate_version=candidate.policy.version,
                          total=len(cases), skipped_erased=skipped_erased)
    segment_paths = ["channel", *(segment_by or [])]
    for path in segment_paths:
        report.segments[path] = {}
    for case in cases:
        result = candidate.evaluate(case.args, case.context)
        tier = combine(floor, result.tier, case.trust_floor)
        row = ReplayRow(case, tier, result.clause_id)
        report.rows.append(row)
        if tier == Tier.AUTO and case.original_tier > Tier.AUTO:
            report.newly_automatic_count += 1
            amount = case.args.get(amount_arg)
            if isinstance(amount, int | float) and not isinstance(amount, bool):
                report.newly_automatic_amount += float(amount)
        for path in segment_paths:
            key = case.channel if path == "channel" else _lookup(case.context, path)
            report.segments[path].setdefault(key, Counter())[row.direction] += 1
    return report

"""Policy change proposals: edit, replay, then a second person publishes.

A proposal pins the exact YAML (by hash) and the replay report it was judged on. Publishing
re-checks that the text is unchanged and that the publisher is not the proposer; the gateway
enforces the same rule again, so the workspace is not the only line of defence.
"""

from __future__ import annotations

import hashlib
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from verita_gateway import Gateway, PolicyError, load_policy_text
from verita_gateway.evidence import EvidenceStore
from verita_gateway.policy import CompiledPolicy
from verita_gateway.replay import ReplayReport, cases_from_evidence, replay


class ProposalError(Exception):
    pass


@dataclass
class ReplayView:
    summary: str
    total: int
    skipped_erased: int
    looser: int
    stricter: int
    newly_automatic_count: int
    newly_automatic_amount: float
    changes: list[dict[str, Any]]
    segments: dict[str, dict[str, dict[str, int]]]

    @classmethod
    def of(cls, report: ReplayReport, limit: int = 50) -> ReplayView:
        changes = [{"request_id": r.case.request_id, "amount": r.case.args.get("amount"),
                    "channel": r.case.channel, "from_tier": int(r.case.original_tier),
                    "from_clause": r.case.original_clause or "default", "to_tier": int(r.new_tier),
                    "to_clause": r.new_clause or "default", "direction": r.direction}
                   for r in report.changed[:limit]]
        segments = {path: {key: dict(Counter(counts)) for key, counts in groups.items()}
                    for path, groups in report.segments.items()}
        return cls(report.summary(), report.total, report.skipped_erased, report.looser, report.stricter,
                   report.newly_automatic_count, report.newly_automatic_amount, changes, segments)


@dataclass
class Proposal:
    id: str
    tenant_id: str
    action: str
    version: str
    base_version: str | None
    text: str
    text_hash: str
    proposer: str
    note: str
    replay: ReplayView
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: str = "open"  # open | published | withdrawn
    decided_by: str | None = None
    decided_reason: str | None = None


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def compile_candidate(text: str, action: str) -> CompiledPolicy:
    candidate = load_policy_text(text, "candidate")
    if candidate.action.name != action:
        raise PolicyError(f"candidate is for '{candidate.action.name}', not '{action}'")
    return candidate


def run_replay(gateway: Gateway, evidence: EvidenceStore, tenant_id: str, candidate: CompiledPolicy,
               segment_by: list[str] | None = None) -> ReplayView:
    cases, erased = cases_from_evidence(evidence.records(tenant_id), evidence.payloads(tenant_id),
                                        candidate.action.name)
    return ReplayView.of(replay(candidate, cases, skipped_erased=erased, segment_by=segment_by))


class ProposalBook:
    def __init__(self, gateway: Gateway, evidence: EvidenceStore) -> None:
        self.gateway, self.evidence = gateway, evidence
        self._items: dict[str, Proposal] = {}
        self._lock = threading.Lock()

    def for_tenant(self, tenant_id: str) -> list[Proposal]:
        return sorted((p for p in self._items.values() if p.tenant_id == tenant_id),
                      key=lambda p: p.created_at, reverse=True)

    def get(self, tenant_id: str, proposal_id: str) -> Proposal:
        p = self._items.get(proposal_id)
        if p is None or p.tenant_id != tenant_id:
            raise ProposalError("no such proposal")
        return p

    def propose(self, tenant_id: str, action: str, text: str, *, proposer: str, note: str,
                segment_by: list[str] | None = None) -> Proposal:
        if not note.strip():
            raise ProposalError("say why this change is needed")
        candidate = compile_candidate(text, action)
        current = self.gateway.policy(tenant_id, action)
        if current and current.policy.version == candidate.policy.version:
            raise ProposalError(f"bump the version: {current.policy.version} is already active")
        view = run_replay(self.gateway, self.evidence, tenant_id, candidate, segment_by)
        h = _hash(text)
        pid = f"pp_{h[:10]}_{len(self._items) + 1}"
        proposal = Proposal(pid, tenant_id, action, candidate.policy.version,
                            current.policy.version if current else None, text, h, proposer, note, view)
        with self._lock:
            self._items[pid] = proposal
        self.evidence.append(tenant_id, "policy_proposed", "-", {
            "proposal_id": pid, "action": action, "version": candidate.policy.version, "text_hash": h,
            "proposer": proposer, "note": note, "replay": view.summary,
        })
        return proposal

    def publish(self, tenant_id: str, proposal_id: str, *, approver: str, reason: str) -> Proposal:
        with self._lock:
            p = self.get(tenant_id, proposal_id)
            if p.status != "open":
                raise ProposalError(f"proposal is already {p.status}")
            if approver == p.proposer:
                raise ProposalError("you proposed this change, so someone else has to publish it")
            if _hash(p.text) != p.text_hash:
                raise ProposalError("proposal text changed after it was replayed")
            current = self.gateway.policy(tenant_id, p.action)
            if (current.policy.version if current else None) != p.base_version:
                raise ProposalError("the active policy changed since this was proposed; replay it again")
            candidate = compile_candidate(p.text, p.action)
            self.gateway.publish_policy(tenant_id, candidate, proposer=p.proposer, approver=approver,
                                        reason=reason, replay_summary=p.replay.summary)
            p.status, p.decided_by, p.decided_reason = "published", approver, reason
            return p

    def withdraw(self, tenant_id: str, proposal_id: str, *, by: str, reason: str) -> Proposal:
        with self._lock:
            p = self.get(tenant_id, proposal_id)
            if p.status != "open":
                raise ProposalError(f"proposal is already {p.status}")
            p.status, p.decided_by, p.decided_reason = "withdrawn", by, reason
        self.evidence.append(tenant_id, "policy_withdrawn", "-", {"proposal_id": proposal_id, "by": by,
                                                                   "reason": reason})
        return p

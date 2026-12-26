"""Governance state that must survive restarts and be shared by every gateway instance.

- Kill switch: which actions are stopped for a tenant.
- Published policies: versions approved through the two-person flow, stored with their YAML so
  any instance can load them. Each publish bumps a per-tenant epoch; instances compare epochs on
  every decision and reload when it moves, so a publish on one node applies everywhere.
- Approver settings: versioned approval limits and the open changes to them (see `approvers`).

If the store cannot be read, the gateway fails closed: the decision escalates.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from .approvers import ApproverSettings


@dataclass(frozen=True)
class PublishedPolicy:
    action: str
    version: str
    content_hash: str
    source: str
    published_by: str


@dataclass(frozen=True)
class GovernanceState:
    killed: frozenset[str]
    epoch: int


class GovernanceStore(Protocol):
    def state(self, tenant_id: str) -> GovernanceState: ...

    def set_killed(self, tenant_id: str, action: str, on: bool, by: str) -> None: ...

    def published(self, tenant_id: str) -> list[PublishedPolicy]: ...

    def publish(self, tenant_id: str, policy: PublishedPolicy) -> None: ...

    def approvers(self, tenant_id: str) -> ApproverSettings | None:
        """The latest version, or None if none was ever stored."""

    def publish_approvers(self, tenant_id: str, settings: ApproverSettings, *, by: str,
                          proposal: dict[str, Any] | None = None) -> bool:
        """Store a new version and close its proposal, all or nothing. False if that version already exists or the
        proposal is no longer open."""

    def approver_proposals(self, tenant_id: str) -> list[dict[str, Any]]:
        """Newest first."""

    def save_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> None: ...

    def close_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> bool:
        """Replace an open proposal with its closed form. False if it isn't open any more."""

    def saw_reviewer(self, tenant_id: str, person: str) -> None: ...

    def reviewers_since(self, tenant_id: str, since: datetime) -> set[str]: ...


class InMemoryGovernanceStore:
    def __init__(self) -> None:
        self._killed: dict[str, set[str]] = {}
        self._policies: dict[str, dict[str, PublishedPolicy]] = {}
        self._epoch: dict[str, int] = {}
        self._approvers: dict[str, ApproverSettings] = {}
        self._proposals: dict[str, dict[str, dict[str, Any]]] = {}
        self._reviewers: dict[str, dict[str, datetime]] = {}
        self._lock = threading.Lock()

    def state(self, tenant_id: str) -> GovernanceState:
        with self._lock:
            return GovernanceState(frozenset(self._killed.get(tenant_id, set())), self._epoch.get(tenant_id, 0))

    def set_killed(self, tenant_id: str, action: str, on: bool, by: str) -> None:
        with self._lock:
            target = self._killed.setdefault(tenant_id, set())
            (target.add if on else target.discard)(action)

    def published(self, tenant_id: str) -> list[PublishedPolicy]:
        with self._lock:
            return list(self._policies.get(tenant_id, {}).values())

    def publish(self, tenant_id: str, policy: PublishedPolicy) -> None:
        with self._lock:
            self._policies.setdefault(tenant_id, {})[policy.action] = policy
            self._epoch[tenant_id] = self._epoch.get(tenant_id, 0) + 1

    def approvers(self, tenant_id: str) -> ApproverSettings | None:
        with self._lock:
            return self._approvers.get(tenant_id)

    def publish_approvers(self, tenant_id: str, settings: ApproverSettings, *, by: str,
                          proposal: dict[str, Any] | None = None) -> bool:
        with self._lock:
            current = self._approvers.get(tenant_id)
            if settings.version != (current.version if current else 0) + 1:
                return False
            if proposal is not None and not self._close(tenant_id, proposal):
                return False
            self._approvers[tenant_id] = settings
            return True

    def approver_proposals(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(d) for d in reversed(self._proposals.get(tenant_id, {}).values())]

    def save_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> None:
        with self._lock:
            self._proposals.setdefault(tenant_id, {})[proposal["id"]] = dict(proposal)

    def close_approver_proposal(self, tenant_id: str, proposal: dict[str, Any]) -> bool:
        with self._lock:
            return self._close(tenant_id, proposal)

    def saw_reviewer(self, tenant_id: str, person: str) -> None:
        with self._lock:
            self._reviewers.setdefault(tenant_id, {})[person] = datetime.now(UTC)

    def reviewers_since(self, tenant_id: str, since: datetime) -> set[str]:
        with self._lock:
            return {who for who, at in self._reviewers.get(tenant_id, {}).items() if at >= since}

    def _close(self, tenant_id: str, proposal: dict[str, Any]) -> bool:
        held = self._proposals.get(tenant_id, {})
        if held.get(proposal["id"], {}).get("status") != "open":
            return False
        held[proposal["id"]] = dict(proposal)
        return True

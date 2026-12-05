"""Governance state that must survive restarts and be shared by every gateway instance.

- Kill switch: which actions are stopped for a tenant.
- Published policies: versions approved through the two-person flow, stored with their YAML so
  any instance can load them. Each publish bumps a per-tenant epoch; instances compare epochs on
  every decision and reload when it moves, so a publish on one node applies everywhere.

If the store cannot be read, the gateway fails closed: the decision escalates.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol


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


class InMemoryGovernanceStore:
    def __init__(self) -> None:
        self._killed: dict[str, set[str]] = {}
        self._policies: dict[str, dict[str, PublishedPolicy]] = {}
        self._epoch: dict[str, int] = {}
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

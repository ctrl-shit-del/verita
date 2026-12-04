"""Customer directory: where the runtime gets facts. The model never supplies them.

A tenant implements this over its CRM, billing and core systems (through connectors or
the Connector Bridge). Policy context comes from here, so a model cannot claim a customer
is in good standing or that a record belongs to them.
"""

from __future__ import annotations

from typing import Any, Protocol

from verita_gateway import DecisionRequest


class CustomerDirectory(Protocol):
    def profile(self, customer_id: str) -> dict[str, Any]:
        """Must include 'email' and 'name'; may include 'value_score' in [0, 1]."""

    def records(self, customer_id: str) -> list[dict[str, Any]]:
        """Recent records the customer may see about themselves (orders, payments, loans...)."""

    def policy_context(self, customer_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        """Facts the policy for `action` needs, read fresh from the system of record."""


class DirectoryContextProvider:
    """Lets the gateway re-read facts right before a write (fresh-state check)."""

    def __init__(self, directory: CustomerDirectory, skip_actions: set[str] | None = None) -> None:
        self._dir = directory
        self._skip = skip_actions or set()

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        if request.action in self._skip:
            return None  # e.g. ticket writes: the directory is not their source of truth
        return self._dir.policy_context(request.subject, request.action, request.args)

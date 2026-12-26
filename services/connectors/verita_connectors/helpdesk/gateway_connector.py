"""Ticket writes go through the gateway like any other write.

Actions (see policies/core/helpdesk.yaml): create_ticket, add_ticket_note, update_ticket.
This connector is what the gateway calls once a ticket write is authorised.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from verita_gateway import ExecutionResult, NotSent

from .base import HelpdeskAdapter, HelpdeskError, HelpdeskOutcomeUnknown, Priority, TicketBrief, TicketStatus


class HelpdeskConnector:
    ACTIONS = ("create_ticket", "add_ticket_note", "update_ticket", "reply_to_customer")

    def __init__(self, adapter: HelpdeskAdapter) -> None:
        self.adapter = adapter

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        # Arguments are read before anything is sent, so a bad one is a plain failure. After that only HelpdeskError
        # says how it went; anything else, such as an unreadable answer, is left to the gateway as unknown.
        try:
            send = self._prepare(action, args, idempotency_key)
        except (KeyError, TypeError, ValueError) as exc:
            raise NotSent(f"bad arguments: {type(exc).__name__}") from exc
        if send is None:
            return ExecutionResult(ok=False, error=f"unsupported action {action}")
        try:
            return send()
        except HelpdeskError as exc:
            return ExecutionResult(ok=False, error=f"helpdesk_error: {exc}",
                                   outcome_unknown=isinstance(exc, HelpdeskOutcomeUnknown))

    def _prepare(self, action: str, args: dict[str, Any],
                 idempotency_key: str) -> Callable[[], ExecutionResult] | None:
        if action == "create_ticket":
            brief = TicketBrief.model_validate(args["brief"])
            if not brief.dedupe_key:
                brief.dedupe_key = idempotency_key

            def create() -> ExecutionResult:
                t = self.adapter.create_ticket(brief)
                return ExecutionResult(ok=True, reference=t.id, detail={"url": t.url, "priority": int(t.priority)})

            return create
        if action not in self.ACTIONS:
            return None
        ticket_id = str(args["ticket_id"])
        if action == "update_ticket":
            status = TicketStatus(args["status"]) if args.get("status") else None
            priority = Priority(int(args["priority"])) if args.get("priority") else None

            def update() -> ExecutionResult:
                return ExecutionResult(ok=True, reference=self.adapter.update_ticket(
                    ticket_id, status=status, priority=priority).id)

            return update
        body, private = str(args["body"]), bool(args.get("private", True))

        def write() -> ExecutionResult:
            if action == "add_ticket_note":
                self.adapter.add_note(ticket_id, body, private=private)
            else:
                self.adapter.reply(ticket_id, body)
            return ExecutionResult(ok=True, reference=ticket_id)

        return write

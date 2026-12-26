"""Ticket writes go through the gateway like any other write.

Actions (see policies/core/helpdesk.yaml): create_ticket, add_ticket_note, update_ticket.
This connector is what the gateway calls once a ticket write is authorised.
"""

from __future__ import annotations

from typing import Any

from verita_gateway import ExecutionResult

from .base import HelpdeskAdapter, HelpdeskError, HelpdeskOutcomeUnknown, Priority, TicketBrief, TicketStatus


class HelpdeskConnector:
    ACTIONS = ("create_ticket", "add_ticket_note", "update_ticket", "reply_to_customer")

    def __init__(self, adapter: HelpdeskAdapter) -> None:
        self.adapter = adapter

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        try:
            if action == "create_ticket":
                brief = TicketBrief.model_validate(args["brief"])
                if not brief.dedupe_key:
                    brief.dedupe_key = idempotency_key
                t = self.adapter.create_ticket(brief)
                return ExecutionResult(ok=True, reference=t.id, detail={"url": t.url, "priority": int(t.priority)})
            if action == "add_ticket_note":
                private = bool(args.get("private", True))
                self.adapter.add_note(str(args["ticket_id"]), str(args["body"]), private=private)
                return ExecutionResult(ok=True, reference=str(args["ticket_id"]))
            if action == "reply_to_customer":
                self.adapter.reply(str(args["ticket_id"]), str(args["body"]))
                return ExecutionResult(ok=True, reference=str(args["ticket_id"]))
            if action == "update_ticket":
                t = self.adapter.update_ticket(
                    str(args["ticket_id"]),
                    status=TicketStatus(args["status"]) if args.get("status") else None,
                    priority=Priority(int(args["priority"])) if args.get("priority") else None,
                )
                return ExecutionResult(ok=True, reference=t.id)
        except (HelpdeskError, KeyError, ValueError) as exc:
            return ExecutionResult(ok=False, error=f"helpdesk_error: {exc}",
                                   outcome_unknown=isinstance(exc, HelpdeskOutcomeUnknown))
        return ExecutionResult(ok=False, error=f"unsupported action {action}")

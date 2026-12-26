"""Helpdesk abstraction: tickets live in the company's helpdesk; Verita writes well-formed ones.

Adapters: BuiltinHelpdesk (no external system, for email-only teams and development)
and FreshdeskAdapter. Zendesk and others implement the same protocol.
"""

from __future__ import annotations

from datetime import datetime
from enum import IntEnum, StrEnum
from typing import Protocol

from pydantic import BaseModel, Field

from verita_gateway.models import utcnow


class Priority(IntEnum):
    P1 = 1  # urgent
    P2 = 2  # high
    P3 = 3  # medium
    P4 = 4  # low


class TicketStatus(StrEnum):
    OPEN = "open"
    PENDING = "pending"
    RESOLVED = "resolved"
    CLOSED = "closed"


OPEN_STATUSES = {TicketStatus.OPEN, TicketStatus.PENDING}


class TicketBrief(BaseModel):
    """What Verita writes on a customer's behalf. Never a raw transcript."""

    requester_email: str
    requester_name: str = ""
    subject: str
    summary: str
    priority: Priority
    priority_reasons: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    customer_snapshot: dict[str, str] = Field(default_factory=dict)
    requests: list[str] = Field(default_factory=list)
    tried: list[str] = Field(default_factory=list)
    suggested_next_step: str = ""
    pending_request_ids: list[str] = Field(default_factory=list)
    dedupe_key: str = ""

    def render(self) -> str:
        lines = [f"Summary: {self.summary}", "",
                 f"Priority: P{int(self.priority)}" + (f" ({'; '.join(self.priority_reasons)})" if self.priority_reasons
                                                     else "")]
        if self.customer_snapshot:
            lines += ["", "Customer:"] + [f"- {k}: {v}" for k, v in self.customer_snapshot.items()]
        if self.requests:
            lines += ["", "Requests:"] + [f"- {r}" for r in self.requests]
        if self.tried:
            lines += ["", "Already tried:"] + [f"- {t}" for t in self.tried]
        if self.suggested_next_step:
            lines += ["", f"Suggested next step: {self.suggested_next_step}"]
        if self.pending_request_ids:
            lines += ["", f"Pending Verita requests: {', '.join(self.pending_request_ids)}"]
        return "\n".join(lines)


class Ticket(BaseModel):
    id: str
    requester_email: str
    subject: str
    description: str
    priority: Priority
    status: TicketStatus
    tags: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    url: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class HelpdeskError(Exception):
    pass


class HelpdeskOutcomeUnknown(HelpdeskError):
    """The request may have been carried out: an attempt timed out or the server failed midway."""


class HelpdeskAdapter(Protocol):
    name: str

    def create_ticket(self, brief: TicketBrief) -> Ticket: ...

    def add_note(self, ticket_id: str, body: str, *, private: bool = True) -> None: ...

    def update_ticket(self, ticket_id: str, *, status: TicketStatus | None = None,
                      priority: Priority | None = None) -> Ticket: ...

    def get_ticket(self, ticket_id: str) -> Ticket: ...

    def open_tickets_for(self, requester_email: str) -> list[Ticket]: ...

    def reply(self, ticket_id: str, body: str) -> None:
        """Public reply the requester receives (Freshdesk: POST /tickets/{id}/reply)."""

    def recent_tickets(self, limit: int = 100) -> list[Ticket]:
        """Newest tickets first; used by the workspace copilot's record search."""

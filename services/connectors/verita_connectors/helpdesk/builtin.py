"""Built-in ticket store: lets Verita run with no external helpdesk (email-only teams, development)."""

from __future__ import annotations

import itertools
import threading

from .base import OPEN_STATUSES, HelpdeskError, Priority, Ticket, TicketBrief, TicketStatus


class BuiltinHelpdesk:
    name = "builtin"

    def __init__(self) -> None:
        self._tickets: dict[str, Ticket] = {}
        self._by_dedupe: dict[str, str] = {}
        self._ids = itertools.count(1001)
        self._lock = threading.Lock()

    def create_ticket(self, brief: TicketBrief) -> Ticket:
        with self._lock:
            if brief.dedupe_key and brief.dedupe_key in self._by_dedupe:
                return self._tickets[self._by_dedupe[brief.dedupe_key]].model_copy()
            tid = f"VT-{next(self._ids)}"
            t = Ticket(id=tid, requester_email=brief.requester_email, subject=brief.subject,
                       description=brief.render(), priority=brief.priority, status=TicketStatus.OPEN,
                       tags=list(brief.tags))
            self._tickets[tid] = t
            if brief.dedupe_key:
                self._by_dedupe[brief.dedupe_key] = tid
            return t.model_copy()

    def add_note(self, ticket_id: str, body: str, *, private: bool = True) -> None:
        with self._lock:
            self._get(ticket_id).notes.append(("[private] " if private else "") + body)

    def update_ticket(self, ticket_id: str, *, status: TicketStatus | None = None,
                      priority: Priority | None = None) -> Ticket:
        with self._lock:
            t = self._get(ticket_id)
            if status is not None:
                t.status = status
            if priority is not None:
                t.priority = priority
            return t.model_copy()

    def get_ticket(self, ticket_id: str) -> Ticket:
        with self._lock:
            return self._get(ticket_id).model_copy()

    def open_tickets_for(self, requester_email: str) -> list[Ticket]:
        with self._lock:
            return [t.model_copy() for t in self._tickets.values()
                    if t.requester_email == requester_email and t.status in OPEN_STATUSES]

    def reply(self, ticket_id: str, body: str) -> None:
        with self._lock:
            t = self._get(ticket_id)
            t.notes.append("[reply] " + body)
            if t.status in OPEN_STATUSES:
                t.status = TicketStatus.PENDING

    def recent_tickets(self, limit: int = 100) -> list[Ticket]:
        with self._lock:
            rows = sorted(self._tickets.values(), key=lambda t: t.created_at, reverse=True)
            return [t.model_copy() for t in rows[:limit]]

    def _get(self, ticket_id: str) -> Ticket:
        try:
            return self._tickets[ticket_id]
        except KeyError as exc:
            raise HelpdeskError(f"ticket {ticket_id} not found") from exc

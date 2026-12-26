"""Freshdesk API v2 adapter.

Auth: API key as the basic-auth username, "X" as the password. Status and priority are
integers. Freshdesk has no idempotency keys, so every ticket Verita creates carries a
`vdk-<hash>` tag; before retrying a create after a network error the adapter looks for a
ticket with that tag, so a retry can never create a duplicate.
"""

from __future__ import annotations

import base64
import hashlib
import time
from collections.abc import Callable
from typing import Any

import httpx

from .base import OPEN_STATUSES, HelpdeskError, HelpdeskOutcomeUnknown, Priority, Ticket, TicketBrief, TicketStatus

# Freshdesk: 1 Low, 2 Medium, 3 High, 4 Urgent.  Verita: P1 urgent ... P4 low.
_TO_FD_PRIORITY = {Priority.P1: 4, Priority.P2: 3, Priority.P3: 2, Priority.P4: 1}
_FROM_FD_PRIORITY = {v: k for k, v in _TO_FD_PRIORITY.items()}
# Freshdesk: 2 Open, 3 Pending, 4 Resolved, 5 Closed.
_TO_FD_STATUS = {TicketStatus.OPEN: 2, TicketStatus.PENDING: 3, TicketStatus.RESOLVED: 4, TicketStatus.CLOSED: 5}
_FROM_FD_STATUS = {v: k for k, v in _TO_FD_STATUS.items()}

try:  # Starlette's TestClient is built on httpx2; production uses httpx.
    import httpx2

    _TRANSPORT_ERRORS: tuple[type[Exception], ...] = (httpx.TransportError, httpx2.TransportError)
except ImportError:  # pragma: no cover
    _TRANSPORT_ERRORS = (httpx.TransportError,)

SOURCE_CHAT = 7
MAX_RETRY_AFTER_SECONDS = 30


def dedupe_tag(key: str) -> str:
    return "vdk-" + hashlib.sha256(key.encode()).hexdigest()[:12]


class FreshdeskAdapter:
    name = "freshdesk"

    def __init__(self, domain_url: str, api_key: str, *, client: httpx.Client | None = None,
                 max_attempts: int = 3, sleep: Callable[[float], None] = time.sleep, timeout: float = 10.0) -> None:
        self._base = domain_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        token = base64.b64encode(f"{api_key}:X".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        self._max_attempts = max_attempts
        self._sleep = sleep

    # ---- protocol ------------------------------------------------------------------
    def create_ticket(self, brief: TicketBrief) -> Ticket:
        tag = dedupe_tag(brief.dedupe_key) if brief.dedupe_key else None
        if tag:
            existing = self._find_by_tag(brief.requester_email, tag)
            if existing:
                return existing
        body: dict[str, Any] = {
            "email": brief.requester_email,
            "subject": brief.subject,
            "description": brief.render().replace("\n", "<br>"),
            "priority": _TO_FD_PRIORITY[brief.priority],
            "status": _TO_FD_STATUS[TicketStatus.OPEN],
            "source": SOURCE_CHAT,
            "tags": [*brief.tags, *([tag] if tag else [])],
        }
        if brief.requester_name:
            body["name"] = brief.requester_name

        def on_ambiguous_failure() -> Ticket | None:
            # The request may have reached Freshdesk before the connection dropped.
            return self._find_by_tag(brief.requester_email, tag) if tag else None

        data = self._request("POST", "/api/v2/tickets", json=body, expect=201, recover=on_ambiguous_failure)
        return data if isinstance(data, Ticket) else self._ticket(data)

    def add_note(self, ticket_id: str, body: str, *, private: bool = True) -> None:
        self._request("POST", f"/api/v2/tickets/{ticket_id}/notes",
                      json={"body": body.replace("\n", "<br>"), "private": private}, expect=201)

    def update_ticket(self, ticket_id: str, *, status: TicketStatus | None = None,
                      priority: Priority | None = None) -> Ticket:
        body: dict[str, Any] = {}
        if status is not None:
            body["status"] = _TO_FD_STATUS[status]
        if priority is not None:
            body["priority"] = _TO_FD_PRIORITY[priority]
        return self._ticket(self._request("PUT", f"/api/v2/tickets/{ticket_id}", json=body, expect=200))

    def get_ticket(self, ticket_id: str) -> Ticket:
        return self._ticket(self._request("GET", f"/api/v2/tickets/{ticket_id}", expect=200))

    def open_tickets_for(self, requester_email: str) -> list[Ticket]:
        rows = self._request("GET", "/api/v2/tickets", params={"email": requester_email}, expect=200)
        tickets = [self._ticket(r) for r in rows]
        return [t for t in tickets if t.status in OPEN_STATUSES]

    def reply(self, ticket_id: str, body: str) -> None:
        self._request("POST", f"/api/v2/tickets/{ticket_id}/reply", json={"body": body.replace("\n", "<br>")},
                      expect=201)

    def recent_tickets(self, limit: int = 100) -> list[Ticket]:
        rows = self._request("GET", "/api/v2/tickets", expect=200, params={
            "per_page": max(1, min(limit, 100)), "order_by": "created_at", "order_type": "desc",
            "include": "description"})
        return [self._ticket(r) for r in rows][:limit]

    # ---- internals -----------------------------------------------------------------
    def _find_by_tag(self, email: str, tag: str) -> Ticket | None:
        rows = self._request("GET", "/api/v2/tickets", params={"email": email}, expect=200)
        for r in rows:
            if tag in (r.get("tags") or []):
                return self._ticket(r)
        return None

    def _ticket(self, r: dict[str, Any]) -> Ticket:
        return Ticket(
            id=str(r["id"]),
            requester_email=str(r.get("email") or r.get("requester_email") or ""),
            subject=str(r.get("subject", "")),
            description=str(r.get("description_text") or r.get("description") or ""),
            priority=_FROM_FD_PRIORITY.get(int(r.get("priority", 1)), Priority.P4),
            status=_FROM_FD_STATUS.get(int(r.get("status", 2)), TicketStatus.OPEN),
            tags=list(r.get("tags") or []),
            url=f"{self._base}/a/tickets/{r['id']}",
        )

    def _request(self, method: str, path: str, *, expect: int, json: Any = None, params: Any = None,
                 recover: Callable[[], Ticket | None] | None = None) -> Any:
        last_error = ""
        failure: type[HelpdeskError] = HelpdeskError
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = self._client.request(method, self._base + path, json=json, params=params,
                                            headers=self._headers)
            except _TRANSPORT_ERRORS as exc:
                last_error = f"network: {type(exc).__name__}"
                failure = HelpdeskOutcomeUnknown
                if recover is not None and (found := recover()) is not None:
                    return found
                self._sleep(min(2 ** attempt, MAX_RETRY_AFTER_SECONDS))
                continue
            if resp.status_code == expect:
                return resp.json() if resp.content else None
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After", "1"))
                last_error = "rate limited"
                self._sleep(min(wait, MAX_RETRY_AFTER_SECONDS))
                continue
            if resp.status_code >= 500:
                last_error = f"server error {resp.status_code}"
                failure = HelpdeskOutcomeUnknown
                if recover is not None and (found := recover()) is not None:
                    return found
                self._sleep(min(2 ** attempt, MAX_RETRY_AFTER_SECONDS))
                continue
            raise failure(f"Freshdesk {method} {path} failed: {resp.status_code} {resp.text[:200]}")
        raise failure(f"Freshdesk {method} {path} failed after {self._max_attempts} attempts: {last_error}")

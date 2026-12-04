"""Inbound helpdesk webhooks (ticket updated, agent replied, resolved).

Freshdesk sends webhooks from automation rules with a payload you define; configure it to
send {"ticket_id", "status", "event"} and a shared-secret header. Verita uses these to
update the customer (WhatsApp/widget) without polling.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel


class TicketEvent(BaseModel):
    ticket_id: str
    event: str  # "updated" | "agent_replied" | "resolved" | ...
    status: str | int | None = None


def build_router(secret: str, on_event: Callable[[str, TicketEvent], None], *, tenant_id: str) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/webhooks/helpdesk")
    def receive(event: TicketEvent, x_verita_secret: Annotated[str | None, Header()] = None) -> dict[str, bool]:
        if not x_verita_secret or not hmac.compare_digest(x_verita_secret, secret):
            raise HTTPException(401, "bad webhook secret")
        on_event(tenant_id, event)
        return {"ok": True}

    return router

"""A local stand-in for the Freshdesk API v2, for tests and demos without a Freshdesk account.

Implements the subset Verita uses: create/get/update/list tickets, add notes, basic auth,
integer status/priority validation, and switchable failure modes (rate limit, 5xx, drop
the connection after the ticket is created).

    uvicorn verita_connectors.helpdesk.freshdesk_mock:app --port 8090
"""

from __future__ import annotations

import base64
import itertools
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, Response

VALID_PRIORITY = {1, 2, 3, 4}
VALID_STATUS = {2, 3, 4, 5}


class MockFreshdesk:
    def __init__(self, api_key: str = "test-key") -> None:
        self.api_key = api_key
        self.tickets: dict[int, dict[str, Any]] = {}
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.ids = itertools.count(1)
        self.fail_next: list[str] = []  # "429", "500", "drop_after_create"
        self.requests = 0


def build_app(state: MockFreshdesk | None = None) -> FastAPI:
    fd = state or MockFreshdesk()
    app = FastAPI(title="Mock Freshdesk")
    app.state.fd = fd

    def auth(authorization: str | None) -> None:
        fd.requests += 1
        expected = "Basic " + base64.b64encode(f"{fd.api_key}:X".encode()).decode()
        if authorization != expected:
            raise HTTPException(401, {"code": "invalid_credentials"})

    def failure() -> Response | None:
        if fd.fail_next and fd.fail_next[0] in {"429", "500"}:
            kind = fd.fail_next.pop(0)
            if kind == "429":
                return Response(status_code=429, headers={"Retry-After": "1"})
            return Response(status_code=500)
        return None

    @app.post("/api/v2/tickets", status_code=201)
    async def create(request: Request, authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if (f := failure()) is not None:
            return f
        body = await request.json()
        if not body.get("email") or not body.get("subject"):
            raise HTTPException(400, {"errors": [{"field": "email/subject", "code": "missing_field"}]})
        if body.get("priority") not in VALID_PRIORITY or body.get("status") not in VALID_STATUS:
            raise HTTPException(400, {"errors": [{"field": "priority/status", "code": "invalid_value"}]})
        tid = next(fd.ids)
        fd.tickets[tid] = {"id": tid, "email": body["email"], "subject": body["subject"],
                           "description": body.get("description", ""), "priority": body["priority"],
                           "status": body["status"], "tags": body.get("tags", []), "source": body.get("source", 2)}
        if fd.fail_next and fd.fail_next[0] == "drop_after_create":
            fd.fail_next.pop(0)
            return Response(status_code=502)  # client sees a failure, but the ticket exists
        return fd.tickets[tid]

    @app.get("/api/v2/tickets/{tid}")
    def get(tid: int, authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if tid not in fd.tickets:
            raise HTTPException(404, {"code": "access_denied"})
        return fd.tickets[tid]

    @app.put("/api/v2/tickets/{tid}")
    async def update(tid: int, request: Request, authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if (f := failure()) is not None:
            return f
        if tid not in fd.tickets:
            raise HTTPException(404, {"code": "access_denied"})
        body = await request.json()
        if "priority" in body and body["priority"] not in VALID_PRIORITY:
            raise HTTPException(400, {"code": "invalid_value"})
        if "status" in body and body["status"] not in VALID_STATUS:
            raise HTTPException(400, {"code": "invalid_value"})
        fd.tickets[tid].update({k: v for k, v in body.items() if k in {"priority", "status"}})
        return fd.tickets[tid]

    @app.get("/api/v2/tickets")
    def list_tickets(email: str | None = None, per_page: int = 30, order_type: str = "desc",
                     authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if (f := failure()) is not None:
            return f
        rows = [t for t in fd.tickets.values() if email is None or t["email"] == email]
        rows.sort(key=lambda t: t["id"], reverse=order_type == "desc")
        return rows if email else rows[:per_page]

    @app.post("/api/v2/tickets/{tid}/reply", status_code=201)
    async def reply(tid: int, request: Request, authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if tid not in fd.tickets:
            raise HTTPException(404, {"code": "access_denied"})
        body = await request.json()
        r = {"body": body.get("body", ""), "reply": True}
        fd.notes.setdefault(tid, []).append(r)
        fd.tickets[tid]["status"] = 3  # pending: waiting on the customer
        return r

    @app.post("/api/v2/tickets/{tid}/notes", status_code=201)
    async def note(tid: int, request: Request, authorization: str | None = Header(None)) -> Any:
        auth(authorization)
        if tid not in fd.tickets:
            raise HTTPException(404, {"code": "access_denied"})
        body = await request.json()
        n = {"body": body.get("body", ""), "private": body.get("private", True)}
        fd.notes.setdefault(tid, []).append(n)
        return n

    return app


app = build_app()

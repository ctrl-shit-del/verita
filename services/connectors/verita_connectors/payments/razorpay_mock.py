"""Local stand-in for the Razorpay refunds API and its webhooks. Synthetic data only.

Implements: POST /v1/payments/{id}/refund with X-Refund-Idempotency semantics (same key and
body returns the same refund; same key with a different body is rejected), basic auth,
over-refund protection, GET /v1/refunds/{id}, GET /v1/payments/{id}/refunds, failure injection, and
helpers that settle a refund and produce a correctly signed webhook body.
"""

from __future__ import annotations

import base64
import itertools
import json
import time
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .razorpay import sign_webhook


def _err(status: int, desc: str, code: str = "BAD_REQUEST_ERROR") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "description": desc, "source": "NA", "step": "NA"}},
                        status_code=status)


class MockRazorpay:
    def __init__(self, key_id: str = "rzp_test_key", key_secret: str = "secret",
                 webhook_secret: str = "whsec") -> None:
        self.key_id, self.key_secret, self.webhook_secret = key_id, key_secret, webhook_secret
        self.payments: dict[str, dict[str, Any]] = {}  # id -> {amount (paise), refunded (paise)}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[str, tuple[str, str]] = {}  # key -> (body fingerprint, refund id)
        self.ids = itertools.count(1)
        self.fail_next: list[str] = []  # "500", "drop_after_create"

    def add_payment(self, payment_id: str, rupees: float) -> None:
        self.payments[payment_id] = {"amount": round(rupees * 100), "refunded": 0}

    def settle(self, refund_id: str, outcome: str = "processed") -> tuple[bytes, str]:
        """Move a refund to processed/failed/speed_changed; return (raw webhook body, signature)."""
        r = self.refunds[refund_id]
        if outcome == "processed":
            r["status"], r["speed_processed"] = "processed", r["speed_processed"] or "instant"
        elif outcome == "failed":
            r["status"] = "failed"
            self.payments[r["payment_id"]]["refunded"] -= r["amount"]
        elif outcome == "speed_changed":
            r["speed_processed"] = "normal"
        body = json.dumps({"entity": "event", "event": f"refund.{outcome}", "contains": ["refund"],
                           "payload": {"refund": {"entity": r}}, "created_at": int(time.time())}).encode()
        return body, sign_webhook(body, self.webhook_secret)


def build_app(state: MockRazorpay | None = None) -> FastAPI:
    rz = state or MockRazorpay()
    app = FastAPI(title="Mock Razorpay")
    app.state.rz = rz

    def authed(authorization: str | None) -> bool:
        return authorization == "Basic " + base64.b64encode(f"{rz.key_id}:{rz.key_secret}".encode()).decode()

    @app.post("/v1/payments/{payment_id}/refund")
    async def refund(payment_id: str, request: Request, authorization: str | None = Header(None),
                     x_refund_idempotency: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid", "BAD_REQUEST_ERROR")
        if rz.fail_next and rz.fail_next[0] == "500":
            rz.fail_next.pop(0)
            return _err(500, "Internal server error", "SERVER_ERROR")
        body = await request.json()
        fingerprint = json.dumps({"p": payment_id, "a": body.get("amount"), "s": body.get("speed")}, sort_keys=True)
        if x_refund_idempotency:
            if x_refund_idempotency in rz.idempotency:
                fp, rid = rz.idempotency[x_refund_idempotency]
                if fp != fingerprint:
                    return _err(400, "Different request with the same idempotency key has already been processed.")
                return rz.refunds[rid]
        pay = rz.payments.get(payment_id)
        if pay is None:
            return _err(400, "The id provided does not exist")
        amount = int(body.get("amount", 0))
        if amount <= 0 or pay["refunded"] + amount > pay["amount"]:
            return _err(400, "The refund amount provided is greater than amount captured")
        rid = f"rfnd_{next(rz.ids):014d}"
        speed = body.get("speed", "normal")
        rz.refunds[rid] = {"id": rid, "entity": "refund", "amount": amount, "currency": "INR",
                           "payment_id": payment_id, "notes": body.get("notes", {}), "status": "pending",
                           "speed_requested": speed, "speed_processed": None, "created_at": int(time.time())}
        pay["refunded"] += amount
        if x_refund_idempotency:
            rz.idempotency[x_refund_idempotency] = (fingerprint, rid)
        if rz.fail_next and rz.fail_next[0] == "drop_after_create":
            rz.fail_next.pop(0)
            return _err(502, "Bad gateway", "SERVER_ERROR")  # refund exists; the client never saw it
        return rz.refunds[rid]

    @app.get("/v1/payments/{payment_id}/refunds")
    def list_refunds(payment_id: str, count: int = 10, authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        items = [r for r in rz.refunds.values() if r["payment_id"] == payment_id][-count:]
        return {"entity": "collection", "count": len(items), "items": items}

    @app.get("/v1/refunds/{refund_id}")
    def get_refund(refund_id: str, authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        if refund_id not in rz.refunds:
            return _err(400, "The id provided does not exist")
        return rz.refunds[refund_id]

    return app


app = build_app()

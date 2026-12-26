"""Local stand-in for the Razorpay refunds API and its webhooks. Synthetic data only.

Implements: POST /v1/payments/{id}/refund with X-Refund-Idempotency semantics (same key and
body returns the same refund; same key with a different body is rejected), basic auth,
over-refund protection, GET for payments, refunds, a payment's refunds and payment links (paged with count and
skip, newest first), failure injection, and helpers that settle a refund and produce a correctly signed webhook body.
"""

from __future__ import annotations

import base64
import itertools
import json
import time
from typing import Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse

from .razorpay import sign_webhook


def _err(status: int, desc: str, code: str = "BAD_REQUEST_ERROR") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "description": desc, "source": "NA", "step": "NA"}},
                        status_code=status)


class MockRazorpay:
    def __init__(self, key_id: str = "rzp_test_key", key_secret: str = "secret",
                 webhook_secret: str = "whsec") -> None:
        self.key_id, self.key_secret, self.webhook_secret = key_id, key_secret, webhook_secret
        self.payments: dict[str, dict[str, Any]] = {}  # id -> {amount, refunded (paise), rrn, status, created_at}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[str, tuple[str, str]] = {}  # key -> (body fingerprint, refund id)
        self.ids = itertools.count(1)
        self.fail_next: list[str] = []  # "500", "drop_after_create"

    def add_payment(self, payment_id: str, rupees: float, *, rrn: str | None = None, status: str = "captured") -> None:
        self.payments[payment_id] = {"amount": round(rupees * 100), "refunded": 0, "rrn": rrn, "status": status,
                                     "created_at": int(time.time())}

    def payment(self, payment_id: str) -> dict[str, Any]:
        """The payment the way the API returns it."""
        p = self.payments[payment_id]
        back = p["refunded"]
        full = back >= p["amount"]
        return {"id": payment_id, "entity": "payment", "amount": p["amount"], "currency": "INR",
                "status": "refunded" if full else p["status"], "method": "upi", "order_id": None,
                "amount_refunded": back, "refund_status": "full" if full else "partial" if back else None,
                "captured": p["status"] == "captured", "email": "void@razorpay.com", "contact": "+919000090000",
                "vpa": "success@razorpay", "notes": [], "error_code": None, "error_reason": None,
                "acquirer_data": {"rrn": p["rrn"]} if p["rrn"] else {}, "created_at": p["created_at"]}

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
        return self.event(f"refund.{outcome}", refund=r, payment=self.payment(r["payment_id"]))

    def event(self, name: str, **entities: dict[str, Any]) -> tuple[bytes, str]:
        """A webhook body and its signature."""
        body = json.dumps({"entity": "event", "account_id": "acc_mock0000000000", "event": name,
                           "contains": list(entities), "payload": {k: {"entity": v} for k, v in entities.items()},
                           "created_at": int(time.time())}).encode()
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

    def page(items: list[dict[str, Any]], count: int, skip: int) -> Any:
        if not 1 <= count <= 100:
            return _err(400, "The count must be between 1 and 100.")
        found = items[::-1][skip:skip + count]
        return {"entity": "collection", "count": len(found), "items": found}

    def between(items: list[dict[str, Any]], start: int, end: int | None) -> list[dict[str, Any]]:
        return [x for x in items if start <= x["created_at"] and (end is None or x["created_at"] <= end)]

    @app.get("/v1/payments/{payment_id}/refunds")
    def list_refunds(payment_id: str, count: int = 10, skip: int = 0,
                     authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        return page([r for r in rz.refunds.values() if r["payment_id"] == payment_id], count, skip)

    @app.get("/v1/refunds")
    def all_refunds(count: int = 10, skip: int = 0, start: int = Query(0, alias="from"),
                    end: int | None = Query(None, alias="to"), authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        return page(between(list(rz.refunds.values()), start, end), count, skip)

    @app.get("/v1/payments")
    def all_payments(count: int = 10, skip: int = 0, start: int = Query(0, alias="from"),
                     end: int | None = Query(None, alias="to"), authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        return page(between([rz.payment(p) for p in rz.payments], start, end), count, skip)

    @app.get("/v1/payments/{payment_id}")
    def get_payment(payment_id: str, authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        return rz.payment(payment_id) if payment_id in rz.payments else _err(400, "The id provided does not exist")

    @app.post("/v1/payment_links/")
    async def payment_link(request: Request, authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        body = await request.json()
        return {"id": "plink_mock", "amount": body["amount"], "status": "created", "payments": None,
                "short_url": "https://rzp.io/i/mock"}

    @app.get("/v1/refunds/{refund_id}")
    def get_refund(refund_id: str, authorization: str | None = Header(None)) -> Any:
        if not authed(authorization):
            return _err(401, "The API key provided is invalid")
        if refund_id not in rz.refunds:
            return _err(400, "The id provided does not exist")
        return rz.refunds[refund_id]

    return app


app = build_app()

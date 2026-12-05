"""POST /webhooks/razorpay: signature-checked refund status updates."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request

from .razorpay import RefundEvent, parse_refund_event, verify_webhook


def build_razorpay_router(webhook_secret: str, on_event: Callable[[RefundEvent], None]) -> APIRouter:
    router = APIRouter()
    seen: set[str] = set()

    @router.post("/webhooks/razorpay")
    async def receive(request: Request,
                      x_razorpay_signature: Annotated[str | None, Header()] = None) -> dict[str, bool]:
        raw = await request.body()
        if not verify_webhook(raw, x_razorpay_signature, webhook_secret):
            raise HTTPException(400, "invalid signature")
        event = parse_refund_event(raw)
        if event is None:
            return {"ok": True}  # not a refund event; acknowledge so Razorpay stops retrying
        key = f"{event.refund_id}:{event.event}"
        if key not in seen:  # Razorpay may deliver the same event more than once
            seen.add(key)
            on_event(event)
        return {"ok": True}

    return router

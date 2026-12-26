"""POST /v1/webhooks/razorpay: signed news about payments and refunds.

Checked against https://razorpay.com/docs/webhooks/ on 26 December 2026. `X-Razorpay-Signature` is the hex HMAC-SHA256
of the raw body with the webhook secret. `x-razorpay-event-id` names the event but isn't covered by the signature. An
event can come more than once and out of order, and anything but a 2xx answer is sent again for 24 hours.

An event only ever updates what we know. The one thing it can change in the gateway is to say that a refund we made
has failed (`Gateway.provider_reversed`), which allows a new request but never makes one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from verita_gateway import Gateway, ProviderReversal, RequestRecord

from ..webhooks import InMemoryWebhookEvents, WebhookEvents
from .razorpay import from_paise, verify_webhook
from .razorpay_source import PAYMENT_ID, Snapshot, clean, snapshot_lines

log = logging.getLogger("verita.webhooks")

PROVIDER = "razorpay"
PATH = "/v1/webhooks/razorpay"
REFUND_EVENTS = {"refund.created", "refund.processed", "refund.failed", "refund.speed_changed"}
PAYMENT_EVENTS = {"payment.captured", "payment.failed"}
MAX_BODY = 256 * 1024
_REFUND_ID = re.compile(r"rfnd_[A-Za-z0-9]+")


class BadEvent(ValueError):
    pass


@dataclass(frozen=True)
class RazorpayEvent:
    event: str
    body_sha256: str
    payment_id: str
    payment: dict[str, Any] | None  # without personal fields
    refund: dict[str, Any] | None = None

    @property
    def refund_id(self) -> str:
        return str(self.refund["id"]) if self.refund else ""

    @property
    def amount(self) -> float:
        entity = self.refund or self.payment
        assert entity is not None
        return from_paise(int(entity["amount"]))

    @property
    def refund_failed(self) -> bool:
        return self.event == "refund.failed" and self.refund is not None and self.refund.get("status") == "failed"

    @property
    def snapshot(self) -> Snapshot | None:
        """The event as a source file for reconciliation. None without the payment: only that has the bank reference."""
        if self.payment is None:
            return None
        items = [self.payment, *([self.refund] if self.refund else [])]
        return Snapshot(f"razorpay_event_{self.body_sha256[:12]}.jsonl",
                        snapshot_lines("payments", items, event=self.event, body_sha256=self.body_sha256))


def _entity(payload: dict[str, Any], kind: str, ids: re.Pattern[str]) -> dict[str, Any]:
    found = payload[kind]["entity"]
    if found.get("entity", kind) != kind or not ids.fullmatch(str(found["id"])) or type(found["amount"]) is not int \
            or found["amount"] <= 0 or not isinstance(found["status"], str):
        raise BadEvent(f"unreadable {kind}")
    return clean({"entity": kind, **found})


def parse_event(raw_body: bytes) -> RazorpayEvent | None:
    """None: a kind of event that isn't used here. Raises BadEvent if it can't be read."""
    try:
        doc = json.loads(raw_body)
        event, digest = doc["event"], hashlib.sha256(raw_body).hexdigest()
        if event not in REFUND_EVENTS | PAYMENT_EVENTS:
            return None
        payment = _entity(doc["payload"], "payment", PAYMENT_ID) if "payment" in doc["payload"] else None
        if event in PAYMENT_EVENTS:
            if payment is None:
                raise BadEvent("no payment in the event")
            return RazorpayEvent(event, digest, str(payment["id"]), payment)
        refund = _entity(doc["payload"], "refund", _REFUND_ID)
        payment_id = str(refund["payment_id"])
        if not PAYMENT_ID.fullmatch(payment_id) or (payment is not None and payment["id"] != payment_id):
            raise BadEvent("the refund and the payment don't belong together")
        return RazorpayEvent(event, digest, payment_id, payment, refund)
    except BadEvent:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BadEvent(type(exc).__name__) from exc


# Called with the event and, if it said that one of our refunds failed, the request behind that refund. It may be
# called again for the same event if something later in the chain fails, so it must be safe to repeat.
Handler = Callable[[RazorpayEvent, RequestRecord | None], None]


class RazorpayEvents:
    """What an authentic event does: tell the gateway, then the handlers in order, then evidence."""

    def __init__(self, gateway: Gateway, tenant_id: str, handlers: Sequence[Handler] = (), *,
                 action: str = "refund_payment") -> None:
        self.gateway, self.tenant_id, self.handlers, self.action = gateway, tenant_id, handlers, action

    def __call__(self, ev: RazorpayEvent, event_id: str) -> None:
        request = None
        if ev.refund_failed:
            assert ev.refund is not None
            request = self.gateway.provider_reversed(self.tenant_id, self.action, ProviderReversal(
                reference=ev.refund_id, target=ev.payment_id, amount=ev.amount, proof=ev.body_sha256,
                key=(ev.refund.get("notes") or {}).get("verita_request")))
        for handle in self.handlers:
            handle(ev, request)
        entity = ev.refund or ev.payment or {}
        self.gateway.record(self.tenant_id, "webhook_received", request.request.request_id if request else "-", {
            "provider": PROVIDER, "event": ev.event, "event_id": event_id, "payload_sha256": ev.body_sha256,
            "payment_id": ev.payment_id, "refund_id": ev.refund_id or None, "status": entity.get("status"),
            "amount": ev.amount})


def build_razorpay_router(webhook_secret: str, on_event: RazorpayEvents,
                          events: WebhookEvents | None = None) -> APIRouter:
    if not webhook_secret.strip():
        raise ValueError("the webhook secret is empty, so nothing could be checked")
    router, seen, tenant_id = APIRouter(), events or InMemoryWebhookEvents(), on_event.tenant_id

    def handle(ev: RazorpayEvent, event_id: str) -> dict[str, bool]:
        claim = seen.claim(tenant_id, PROVIDER, event_id, ev.body_sha256)
        if claim == "done":
            return {"ok": True, "duplicate": True}
        if claim == "busy":
            raise HTTPException(503, "this event is being handled")
        try:
            on_event(ev, event_id)
            seen.finish(tenant_id, PROVIDER, ev.body_sha256)
        except Exception as exc:  # not acknowledged, so Razorpay sends it again
            seen.release(tenant_id, PROVIDER, ev.body_sha256)
            log.warning("webhook not handled: %s %s", ev.event, type(exc).__name__)
            raise HTTPException(503, "not handled yet; send it again") from exc
        return {"ok": True}

    @router.post(PATH)
    async def receive(request: Request, x_razorpay_signature: Annotated[str | None, Header()] = None,
                      x_razorpay_event_id: Annotated[str | None, Header()] = None) -> dict[str, bool]:
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                raise HTTPException(413, "too large")
        if not verify_webhook(raw, x_razorpay_signature, webhook_secret):  # before anything reads the body
            raise HTTPException(400, "invalid signature")
        try:
            ev = parse_event(raw)
        except BadEvent as exc:
            raise HTTPException(400, "unreadable event") from exc
        if ev is None:
            return {"ok": True}  # not one we use; acknowledged so it isn't sent again
        return await run_in_threadpool(handle, ev, (x_razorpay_event_id or "").strip()[:200])

    return router


def tenant_for(env: Mapping[str, str], tenants: Sequence[str]) -> str:
    """Whose Razorpay account it is. With several tenants that has to be said, never guessed."""
    named = env.get("RAZORPAY_TENANT", "").strip()
    if named:
        if named not in tenants:
            raise ValueError("RAZORPAY_TENANT isn't one of the configured tenants")
        return named
    if len(tenants) != 1:
        raise ValueError("set RAZORPAY_TENANT: the Razorpay account belongs to one tenant")
    return tenants[0]


def webhook_from_env(env: Mapping[str, str], gateway: Gateway, events: WebhookEvents | None = None,
                     handlers: Sequence[Handler] = ()) -> APIRouter | None:
    """The route, or None when RAZORPAY_WEBHOOK_SECRET isn't set."""
    secret = env.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not secret:
        return None
    return build_razorpay_router(secret, RazorpayEvents(gateway, tenant_for(env, gateway.tenants()), handlers), events)

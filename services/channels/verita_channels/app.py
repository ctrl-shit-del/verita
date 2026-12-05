"""Channel endpoints.

    GET  /webhooks/whatsapp     Meta's verification handshake
    POST /webhooks/whatsapp     inbound customer messages (signature-checked)
    POST /webhooks/email        inbound email from the mail provider (signed, sender-authenticated)
    POST /v1/widget/messages    website widget: send a message (signed identity token)
    GET  /v1/widget/events      website widget: poll for replies and proactive updates
    GET  /widget.js             the embeddable widget
    GET  /demo                  a host page that embeds the widget (development only)

Provider webhooks (payments, helpdesk) are mounted by the caller with `extra_routers`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel

from .conversation import ConversationService, MemoryOutbox, verify_widget_token
from .mail import InMemoryThreadStore, ThreadStore, remember_inbound, verify_inbound
from .mail import parse_inbound as parse_email
from .whatsapp import parse_inbound, verify_handshake, verify_signature

STATIC = Path(__file__).with_name("static")


class WidgetMessage(BaseModel):
    text: str


def create_channel_app(service: ConversationService, *, widget_secret: str, whatsapp_verify_token: str,
                       whatsapp_app_secret: str, widget_outbox: MemoryOutbox,
                       on_whatsapp_inbound: Callable[[str], None] | None = None,
                       extra_routers: list[APIRouter] | None = None, demo_token: str | None = None,
                       email_secret: str | None = None, email_threads: ThreadStore | None = None) -> FastAPI:
    app = FastAPI(title="Verita channels")
    seen_message_ids: set[str] = set()

    @app.get("/webhooks/whatsapp")
    def wa_verify(request: Request) -> Response:
        challenge = verify_handshake(dict(request.query_params), whatsapp_verify_token)
        if challenge is None:
            raise HTTPException(403, "verification failed")
        return PlainTextResponse(challenge)

    @app.post("/webhooks/whatsapp")
    async def wa_inbound(request: Request,
                         x_hub_signature_256: Annotated[str | None, Header()] = None) -> dict[str, bool]:
        raw = await request.body()
        if not verify_signature(raw, x_hub_signature_256, whatsapp_app_secret):
            raise HTTPException(401, "bad signature")
        for msg in parse_inbound(raw):
            if msg.message_id in seen_message_ids:  # Meta retries deliveries; handle each message once
                continue
            seen_message_ids.add(msg.message_id)
            if on_whatsapp_inbound:
                on_whatsapp_inbound(msg.wa_id)
            if msg.kind == "unsupported":
                service.outboxes["whatsapp"].deliver(msg.wa_id, _text("I can only read text messages for now."))
                continue
            service.handle_whatsapp(msg.wa_id, msg.text)
        return {"ok": True}

    threads: ThreadStore = email_threads or InMemoryThreadStore()

    @app.post("/webhooks/email")
    async def email_inbound(request: Request, x_verita_timestamp: Annotated[str | None, Header()] = None,
                            x_verita_signature: Annotated[str | None, Header()] = None) -> dict[str, bool]:
        if not email_secret:
            raise HTTPException(404, "email channel not configured")
        raw = await request.body()
        if not verify_inbound(raw, x_verita_timestamp, x_verita_signature, email_secret):
            raise HTTPException(401, "bad signature")
        try:
            msg = parse_email(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if threads.seen(msg.message_id):
            return {"ok": True}  # provider retry
        remember_inbound(threads, msg)
        service.handle_email(msg.from_addr, msg.text, authenticated=msg.authenticated)
        return {"ok": True}

    def widget_identity(authorization: str | None) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing widget token")
        ident = verify_widget_token(authorization.removeprefix("Bearer "), widget_secret)
        if ident is None or ident[0] != service.tenant_id:
            raise HTTPException(401, "invalid or expired widget token")
        return ident[1]

    @app.post("/v1/widget/messages")
    def widget_send(body: WidgetMessage, authorization: Annotated[str | None, Header()] = None) -> dict[str, Any]:
        customer = widget_identity(authorization)
        if not body.text.strip() or len(body.text) > 4000:
            raise HTTPException(400, "message must be 1-4000 characters")
        service.handle_widget(customer, body.text)
        return {"messages": widget_outbox.drain(customer)}

    @app.get("/v1/widget/events")
    def widget_events(authorization: Annotated[str | None, Header()] = None) -> dict[str, Any]:
        return {"messages": widget_outbox.drain(widget_identity(authorization))}

    @app.get("/widget.js")
    def widget_js() -> Response:
        return Response((STATIC / "widget.js").read_text(), media_type="application/javascript")

    @app.get("/demo")
    def demo() -> HTMLResponse:
        if demo_token is None:
            raise HTTPException(404)
        html = (STATIC / "demo.html").read_text().replace("{{TOKEN}}", demo_token)
        return HTMLResponse(html)

    for r in extra_routers or []:
        app.include_router(r)
    return app


def _text(t: str) -> Any:
    from .conversation import OutMessage

    return OutMessage(t)

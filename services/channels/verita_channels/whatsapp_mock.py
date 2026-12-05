"""Local stand-in for the WhatsApp Cloud API: records what would be sent and enforces the rules
that matter (bearer token, message shapes, button limits, 24-hour window, approved templates)."""

from __future__ import annotations

import itertools
import json
import time
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .whatsapp import SERVICE_WINDOW_SECONDS, sign


class MockWhatsApp:
    def __init__(self, token: str = "wa-token", app_secret: str = "app-secret",
                 approved_templates: tuple[str, ...] = ("verita_update",)) -> None:
        self.token = token
        self.app_secret = app_secret
        self.approved = set(approved_templates)
        self.sent: list[dict[str, Any]] = []
        self.last_inbound: dict[str, float] = {}
        self.ids = itertools.count(1)
        self.now = time.time

    def inbound(self, wa_id: str, text: str | None = None, button_id: str | None = None) -> tuple[bytes, str]:
        """Build a signed webhook body for a customer message, as Meta would send it."""
        self.last_inbound[wa_id] = self.now()
        msg: dict[str, Any] = {"from": wa_id, "id": f"wamid.in{next(self.ids)}", "timestamp": str(int(self.now()))}
        if button_id is not None:
            msg |= {"type": "interactive", "interactive": {"type": "button_reply",
                                                           "button_reply": {"id": button_id, "title": button_id}}}
        else:
            msg |= {"type": "text", "text": {"body": text or ""}}
        body = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [
            {"field": "messages", "value": {"messaging_product": "whatsapp",
                                            "metadata": {"phone_number_id": "PNID"},
                                            "messages": [msg]}}]}]}).encode()
        return body, sign(body, self.app_secret)

    def texts_to(self, wa_id: str) -> list[str]:
        out = []
        for m in self.sent:
            if m["to"] != wa_id:
                continue
            if m["type"] == "text":
                out.append(m["text"]["body"])
            elif m["type"] == "interactive":
                out.append(m["interactive"]["body"]["text"])
            elif m["type"] == "template":
                out.append("[template " + m["template"]["name"] + "] " +
                           " ".join(p["text"] for p in m["template"]["components"][0]["parameters"]))
        return out


def build_app(state: MockWhatsApp | None = None) -> FastAPI:
    wa = state or MockWhatsApp()
    app = FastAPI(title="Mock WhatsApp Cloud API")
    app.state.wa = wa

    def err(code: int, msg: str) -> JSONResponse:
        return JSONResponse({"error": {"message": msg, "code": code}}, status_code=400 if code != 190 else 401)

    @app.post("/{version}/{phone_number_id}/messages")
    async def send(version: str, phone_number_id: str, request: Request,
                   authorization: str | None = Header(None)) -> Any:
        if authorization != f"Bearer {wa.token}":
            return err(190, "Invalid OAuth access token")
        p = await request.json()
        to, kind = p.get("to"), p.get("type")
        if p.get("messaging_product") != "whatsapp" or not to:
            return err(100, "Invalid parameter")
        if kind == "template":
            if p["template"]["name"] not in wa.approved:
                return err(132001, "Template name does not exist in the translation")
        else:
            last = wa.last_inbound.get(to)
            if last is None or wa.now() - last >= SERVICE_WINDOW_SECONDS:
                return err(131047, "Re-engagement message: more than 24 hours since the customer last replied")
            if kind == "interactive":
                buttons = p["interactive"]["action"]["buttons"]
                if not 1 <= len(buttons) <= 3 or any(len(b["reply"]["title"]) > 20 for b in buttons):
                    return err(131009, "Parameter value is not valid")
            elif kind != "text":
                return err(100, "Unsupported message type")
        wa.sent.append(p)
        return {"messaging_product": "whatsapp", "contacts": [{"input": to, "wa_id": to}],
                "messages": [{"id": f"wamid.out{next(wa.ids)}"}]}

    return app

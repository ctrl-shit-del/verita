"""WhatsApp Business Platform (Cloud API) channel, using the tenant's own WhatsApp Business account.

- Webhook handshake: GET with hub.mode=subscribe, hub.verify_token, hub.challenge -> echo challenge.
- Webhook events: POST signed with X-Hub-Signature-256 = "sha256=" + HMAC-SHA256(raw body, app secret).
- Sending: POST {graph}/{version}/{phone_number_id}/messages with a bearer token.
- 24-hour customer service window: free-form messages are only allowed within 24 hours of the
  customer's last message; outside it, only approved templates. `send_update` picks for you.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

GRAPH = "https://graph.facebook.com"
SERVICE_WINDOW_SECONDS = 24 * 60 * 60
MAX_BUTTONS = 3
MAX_BUTTON_TITLE = 20


class WhatsAppError(Exception):
    pass


def verify_signature(raw_body: bytes, header: str | None, app_secret: str) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def sign(raw_body: bytes, app_secret: str) -> str:
    return "sha256=" + hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()


def verify_handshake(params: dict[str, str], verify_token: str) -> str | None:
    """Return the challenge to echo, or None to refuse."""
    token = params.get("hub.verify_token", "")
    if params.get("hub.mode") == "subscribe" and hmac.compare_digest(token, verify_token):
        return params.get("hub.challenge", "")
    return None


@dataclass(frozen=True)
class InboundMessage:
    wa_id: str  # sender's WhatsApp id (phone number in international format, no +)
    message_id: str
    timestamp: int
    text: str  # message text, or the id of a tapped reply button
    kind: str  # "text" | "button" | "unsupported"


def parse_inbound(raw_body: bytes) -> list[InboundMessage]:
    doc = json.loads(raw_body)
    out: list[InboundMessage] = []
    for entry in doc.get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []) or []:
                kind, text = "unsupported", ""
                if m.get("type") == "text":
                    kind, text = "text", m.get("text", {}).get("body", "")
                elif m.get("type") == "interactive":
                    reply = m.get("interactive", {}).get("button_reply") or m.get("interactive", {}).get("list_reply")
                    if reply:
                        kind, text = "button", reply.get("id", "")
                elif m.get("type") == "button":
                    kind, text = "button", m.get("button", {}).get("payload", "")
                out.append(InboundMessage(wa_id=str(m.get("from", "")), message_id=str(m.get("id", "")),
                                          timestamp=int(m.get("timestamp", 0)), text=text, kind=kind))
    return out


class ServiceWindow:
    """Tracks each customer's last inbound message for the 24-hour rule."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._clock = clock

    def touch(self, wa_id: str, at: float | None = None) -> None:
        with self._lock:
            self._last[wa_id] = at if at is not None else self._clock()

    def is_open(self, wa_id: str) -> bool:
        last = self._last.get(wa_id)
        return last is not None and self._clock() - last < SERVICE_WINDOW_SECONDS


class WhatsAppClient:
    def __init__(self, phone_number_id: str, access_token: str, *, version: str = "v23.0", base_url: str = GRAPH,
                 client: httpx.Client | None = None, window: ServiceWindow | None = None,
                 update_template: str = "verita_update", template_language: str = "en") -> None:
        self._url = f"{base_url.rstrip('/')}/{version}/{phone_number_id}/messages"
        self._headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
        self._client = client or httpx.Client(timeout=10.0)
        self.window = window or ServiceWindow()
        self.update_template = update_template
        self.template_language = template_language

    def send_text(self, to: str, body: str) -> str:
        return self._send({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                           "type": "text", "text": {"preview_url": False, "body": body[:4096]}})

    def send_buttons(self, to: str, body: str, buttons: list[tuple[str, str]]) -> str:
        if not 1 <= len(buttons) <= MAX_BUTTONS:
            raise WhatsAppError(f"reply buttons must number 1..{MAX_BUTTONS}")
        return self._send({"messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
                           "type": "interactive", "interactive": {
                               "type": "button", "body": {"text": body[:1024]},
                               "action": {"buttons": [{"type": "reply", "reply": {"id": bid[:256],
                                                                                  "title": title[:MAX_BUTTON_TITLE]}}
                                                      for bid, title in buttons]}}})

    def send_template(self, to: str, name: str, params: list[str]) -> str:
        return self._send({"messaging_product": "whatsapp", "to": to, "type": "template", "template": {
            "name": name, "language": {"code": self.template_language},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": p[:1024]} for p in params]}]}})

    def send_update(self, to: str, body: str) -> str:
        """Free text inside the 24-hour window, the approved update template outside it."""
        if self.window.is_open(to):
            return self.send_text(to, body)
        return self.send_template(to, self.update_template, [body])

    def _send(self, payload: dict[str, Any]) -> str:
        resp = self._client.post(self._url, json=payload, headers=self._headers)
        if resp.status_code != 200:
            raise WhatsAppError(f"WhatsApp send failed: {resp.status_code} {resp.text[:200]}")
        return str(resp.json()["messages"][0]["id"])

"""Conversation service: channels in, agent runtime in the middle, channels out.

Responsibilities:
- Identity per channel: WhatsApp sender number -> customer (via the tenant's directory);
  website widget -> a signed identity token issued by the host site.
- Sessions per (channel, user), so a conversation resumes where it stopped.
- Step-up verification: when a decision needs it, send a one-time code by SMS and catch the
  customer's reply before the model sees it. Codes never enter the transcript.
- Follow-through: remember which system-of-record reference (payment, order or ticket id) belongs to
  which conversation, and notify the customer when a webhook reports a change.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from verita_agent import AgentReply, AgentRuntime, Session
from verita_gateway import InvalidTransition, RequestState

from .otp import OtpService, SmsError, SmsSender, VerifyResult
from .stores import ConversationStore, InMemoryConversationStore, InMemoryOutboxStore, OutboxStore

log = logging.getLogger("verita.channels")

CODE = re.compile(r"^\s*(\d{6})\s*$")
RESEND = {"resend code", "resend", "resend_otp", "send again"}


# ---- outbound ---------------------------------------------------------------------------
@dataclass
class OutMessage:
    text: str
    buttons: list[tuple[str, str]] = field(default_factory=list)  # (id, title)
    citations: list[dict[str, str]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


class Outbox(Protocol):
    def deliver(self, user_key: str, message: OutMessage, *, proactive: bool = False) -> None: ...


class MemoryOutbox:
    """Widget outbox: messages wait in the store until the widget polls for them."""

    def __init__(self, store: OutboxStore | None = None) -> None:
        self._store: OutboxStore = store or InMemoryOutboxStore()

    def deliver(self, user_key: str, message: OutMessage, *, proactive: bool = False) -> None:
        self._store.push(user_key, {"text": message.text, "buttons": message.buttons,
                                    "citations": message.citations, "meta": message.meta,
                                    "proactive": proactive, "ts": time.time()})

    def drain(self, user_key: str) -> list[dict[str, Any]]:
        return self._store.drain(user_key)


class WhatsAppOutbox:
    def __init__(self, client: Any) -> None:  # verita_channels.whatsapp.WhatsAppClient
        self._wa = client

    def deliver(self, user_key: str, message: OutMessage, *, proactive: bool = False) -> None:
        if proactive:
            self._wa.send_update(user_key, message.text)  # template outside the 24h window
        elif message.buttons:
            self._wa.send_buttons(user_key, message.text, message.buttons[:3])
        else:
            self._wa.send_text(user_key, message.text)


class SmsOutbox:
    """Plain text to a phone number, for messages the customer is owed. Nobody chats with us by SMS."""

    def __init__(self, sender: SmsSender) -> None:
        self._sender = sender

    def deliver(self, user_key: str, message: OutMessage, *, proactive: bool = False) -> None:
        self._sender.send(user_key, message.text)


# ---- widget identity tokens ----------------------------------------------------------------
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_widget_token(tenant_id: str, customer_id: str, secret: str, ttl_seconds: int = 3600,
                       now: float | None = None) -> str:
    """The host site calls this server-side for its logged-in user and passes it to the widget."""
    body = _b64(json.dumps({"t": tenant_id, "c": customer_id, "exp": int((now or time.time()) + ttl_seconds)},
                           separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_widget_token(token: str, secret: str, now: float | None = None) -> tuple[str, str] | None:
    try:
        body, sig = token.split(".", 1)
        expected = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, sig):
            return None
        claims = json.loads(_unb64(body))
        if int(claims["exp"]) < int(now or time.time()):
            return None
        return str(claims["t"]), str(claims["c"])
    except (ValueError, KeyError, TypeError):
        return None


# ---- the service ----------------------------------------------------------------------------
EMAIL_UNVERIFIED = ("Thanks for your email. We couldn't confirm it really came from your address, so we can't "
                    "look at your account over email this time. Please reply from your usual mail app, message us "
                    "on WhatsApp from your registered number, or chat with us after logging in on our website.")

RECONCILED_DONE = "We've checked, and your earlier request did go through."
RECONCILED_NOT_DONE = ("We've checked, and your earlier request didn't go through, so nothing was changed. "
                       "If you still need it, please ask again.")
REVIEW_DECLINED = ("Our team reviewed your request and couldn't approve it this time. They'll follow up with the "
                   "details, and you can reply here if you have questions.")


@dataclass
class _Conv:
    session: Session
    channel: str
    user_key: str
    awaiting_code_for: str | None = None


class ConversationService:
    def __init__(self, *, tenant_id: str, runtime: AgentRuntime, otp: OtpService,
                 phone_of: Callable[[str], str | None], outboxes: dict[str, Outbox],
                 whatsapp_customer: Callable[[str], str | None] | None = None,
                 email_customer: Callable[[str], str | None] | None = None,
                 email_of: Callable[[str], str | None] | None = None,
                 store: ConversationStore | None = None) -> None:
        self.tenant_id = tenant_id
        self.runtime = runtime
        self.gateway = runtime.toolbox.gateway
        self.otp = otp
        self.phone_of = phone_of
        self.outboxes = outboxes
        self.whatsapp_customer = whatsapp_customer
        self.email_customer = email_customer
        self.email_of = email_of
        self.store: ConversationStore = store or InMemoryConversationStore()

    # -- entry points --
    def handle_whatsapp(self, wa_id: str, text: str) -> list[OutMessage]:
        customer = self.whatsapp_customer(wa_id) if self.whatsapp_customer else None
        if customer is None:
            msgs = [OutMessage("Hi! I couldn't find an account linked to this number. Please message us from the "
                               "number registered with your account, or log in on our website to chat.")]
        else:
            msgs = self.handle("whatsapp", wa_id, customer, text)
        for m in msgs:
            self.outboxes["whatsapp"].deliver(wa_id, m)
        return msgs

    def handle_email(self, address: str, text: str, *, authenticated: bool) -> list[OutMessage]:
        """`authenticated`: the provider reported DMARC/aligned-DKIM pass for the From address."""
        customer = self.email_customer(address) if self.email_customer and authenticated else None
        if not text.strip():
            msgs = [OutMessage("Thanks for your email. It looks empty on our side; could you write your question "
                               "in the message body?")]
        elif customer is None and self.email_customer and self.email_customer(address) and not authenticated:
            msgs = [OutMessage(EMAIL_UNVERIFIED)]
        elif customer is None:
            msgs = [OutMessage("Thanks for writing to us. We couldn't find an account for this email address. "
                               "Please write from the address registered with your account, or chat with us after "
                               "logging in on our website.")]
        else:
            msgs = self.handle("email", address, customer, text)
        for m in msgs:
            self.outboxes["email"].deliver(address, m)
        return msgs

    def handle_widget(self, customer_id: str, text: str) -> list[OutMessage]:
        msgs = self.handle("widget", customer_id, customer_id, text)
        for m in msgs:
            self.outboxes["widget"].deliver(customer_id, m)
        return msgs

    def handle(self, channel: str, user_key: str, customer_id: str, text: str) -> list[OutMessage]:
        with self.store.lock(channel, user_key):  # one message at a time per conversation, across servers
            conv = self._conv(channel, user_key, customer_id)
            try:
                return self._handle(conv, text)
            finally:
                self.store.save(channel, user_key, conv.session, conv.awaiting_code_for)

    def transcript(self, channel: str, user_key: str) -> list[dict[str, Any]]:
        loaded = self.store.load(channel, user_key)
        return [] if loaded is None else loaded[0].messages

    def _handle(self, conv: _Conv, text: str) -> list[OutMessage]:
        if conv.awaiting_code_for:
            if (m := CODE.match(text)) is not None:
                return self._check_code(conv, m.group(1))  # never reaches the model or the transcript
            if text.strip().lower() in RESEND:
                return self._send_code(conv, conv.awaiting_code_for, resent=True)
        elif CODE.match(text):
            # Looks like a one-time code but nothing is waiting for one: keep it out of the model.
            return [OutMessage("That looks like a verification code, but nothing is waiting for one right now. "
                               "Please never share codes with anyone, including us.")]
        reply = self.runtime.handle(conv.session, text)
        return self._after_reply(conv, reply)

    def on_reference_event(self, reference: str, message: str | None, *, alert_team: bool = False,
                           alert_flags: list[str] | None = None,
                           evidence: dict[str, Any] | None = None) -> bool:
        """A webhook reported a change to something this service created (a payment, an order, a ticket)."""
        self.gateway.record(self.tenant_id, "external_status", reference, evidence or {"reference": reference})
        target = self.store.target(reference)
        if target is None:
            return False
        if alert_team:
            with self.store.lock(*target):
                loaded = self.store.load(*target)
                if loaded is not None:
                    session, awaiting = loaded
                    self.runtime.toolbox.ensure_ticket(session, _events(), f"Follow-up needed on {reference}: "
                                                       f"{message or 'status changed'}", flags=alert_flags,
                                                       urgency=0.7)
                    self.store.save(*target, session, awaiting)
        if message:
            self.outboxes[target[0]].deliver(target[1], OutMessage(message, meta={"reference": reference}),
                                             proactive=True)
        return True

    def on_review(self, request_id: str, *, approved: bool, token: str | None = None) -> bool:
        """A reviewer approved or rejected a request this service is waiting on; finish it and tell the customer."""
        target = self.store.target(request_id)
        if target is None:
            return False
        with self.store.lock(*target):
            loaded = self.store.load(*target)
            if loaded is None:
                return False
            session, awaiting = loaded
            conv = _Conv(session, target[0], target[1], awaiting)
            if approved and token:
                reply = self.runtime.resume(session, request_id, token)
                self._watch_executed(conv, reply)
                msg = OutMessage(reply.text, meta={"decisions": reply.decisions, "reviewed": True})
            else:
                session.pending.pop(request_id, None)
                msg = OutMessage(REVIEW_DECLINED, meta={"request_id": request_id, "reviewed": True})
            self.store.save(*target, session, conv.awaiting_code_for)
        self.outboxes[target[0]].deliver(target[1], msg, proactive=True)
        return True

    def on_reconciled(self, request_id: str, *, happened: bool) -> bool:
        """The team found out what really happened to an unclear attempt; tell the customer."""
        target = self.store.target(request_id)
        if target is None:
            return False
        rec = self.gateway.get(self.tenant_id, request_id)
        if happened and rec.result and rec.result.reference:
            self.store.watch(rec.result.reference, *target)  # later status changes reach the same conversation
        text = (rec.decision.completion_message or RECONCILED_DONE) if happened else RECONCILED_NOT_DONE
        self.outboxes[target[0]].deliver(target[1], OutMessage(text, meta={"request_id": request_id}), proactive=True)
        return True

    # -- messages from another service (verita_disputes.Notices) --
    @property
    def channels(self) -> set[str]:
        return set(self.outboxes)

    def address_for(self, channel: str, reference: str, customer_id: str) -> str | None:
        """Where this customer reads a channel: the conversation `reference` (a session id) belongs to, or else the
        address on their account. Never a conversation of someone else."""
        if channel not in self.outboxes:
            return None
        target = self.store.target(reference)
        if target is not None and target[0] == channel:
            loaded = self.store.load(*target)
            if loaded is not None and loaded[0].customer_id == customer_id:
                return target[1]
        if channel == "widget":
            return customer_id
        if channel == "email":
            return self.email_of(customer_id) if self.email_of else None
        return self.phone_of(customer_id)

    def tell(self, channel: str, address: str, customer_id: str, text: str, *, reference: str) -> None:
        """Send a message and keep it in the conversation, so the customer's next message builds on it. Raises when it
        wasn't sent."""
        with self.store.lock(channel, address):
            conv = self._conv(channel, address, customer_id)
            self.outboxes[channel].deliver(address, OutMessage(text, meta={"reference": reference}), proactive=True)
            try:
                if not conv.session.messages:  # models expect the customer to speak first
                    conv.session.messages.append({"role": "user", "content": "(I reported a problem earlier.)"})
                conv.session.messages.append({"role": "assistant", "content": text})
                self.store.save(channel, address, conv.session, conv.awaiting_code_for)
            except Exception as exc:  # it was sent: an error here would send it twice
                log.warning("sent message not kept: %s", type(exc).__name__)

    # -- internals --
    def _conv(self, channel: str, user_key: str, customer_id: str) -> _Conv:
        loaded = self.store.load(channel, user_key)
        if loaded is None or loaded[0].customer_id != customer_id:
            session = Session(tenant_id=self.tenant_id, customer_id=customer_id, channel=channel)
            self.store.watch(session.session_id, channel, user_key)
            return _Conv(session, channel, user_key)
        return _Conv(loaded[0], channel, user_key, loaded[1])

    def _after_reply(self, conv: _Conv, reply: AgentReply) -> list[OutMessage]:
        out = [OutMessage(reply.text, citations=reply.citations,
                          meta={"decisions": reply.decisions, "ticket": reply.ticket})]
        self._watch_executed(conv, reply)
        needs_code = [d for d in reply.decisions if d["state"] == RequestState.AWAITING_STEP_UP.value]
        if needs_code:
            out += self._send_code(conv, needs_code[-1]["request_id"])
        return out

    def _watch_executed(self, conv: _Conv, reply: AgentReply) -> None:
        for d in reply.decisions:
            if d["state"] in {RequestState.AWAITING_APPROVAL.value, RequestState.NEEDS_RECONCILIATION.value}:
                self.store.watch(d["request_id"], conv.channel, conv.user_key)  # the team's answer comes back here
            if d["state"] == RequestState.EXECUTED.value:
                rec = self.gateway.get(self.tenant_id, d["request_id"])
                if rec.result and rec.result.reference:
                    self.store.watch(rec.result.reference, conv.channel, conv.user_key)
        if reply.ticket and reply.ticket.get("ticket_id"):
            self.store.watch(str(reply.ticket["ticket_id"]), conv.channel, conv.user_key)

    def _send_code(self, conv: _Conv, request_id: str, resent: bool = False) -> list[OutMessage]:
        phone = self.phone_of(conv.session.customer_id)
        if not phone:
            return [OutMessage("I can't verify you on this channel, so I've passed this to our team.")]
        conv.awaiting_code_for = request_id
        try:
            self.otp.issue(request_id, phone)
        except SmsError:  # nothing has run; the request keeps waiting and the customer can ask again
            return [OutMessage("I couldn't send your verification code just now. Please try again in a minute.",
                               buttons=[("resend_otp", "Resend code")])]
        lead = "I've sent a new code" if resent else "I've sent a 6-digit code"
        return [OutMessage(f"{lead} by SMS to your phone ending {phone[-4:]}. Reply here with the code to continue. "
                           "Our team will never ask you for it.", buttons=[("resend_otp", "Resend code")])]

    def _check_code(self, conv: _Conv, code: str) -> list[OutMessage]:
        rid = conv.awaiting_code_for or ""
        result = self.otp.verify(rid, code)
        if result == VerifyResult.OK:
            conv.awaiting_code_for = None
            try:
                token = self.gateway.confirm_step_up(self.tenant_id, rid, method="sms_otp")
            except InvalidTransition:  # it waited too long and was closed
                conv.session.pending.pop(rid, None)
                return [OutMessage("That request has expired, so nothing was changed. Please ask again if you still "
                                   "need it.")]
            reply = self.runtime.resume(conv.session, rid, token)
            self._watch_executed(conv, reply)
            return [OutMessage(reply.text, meta={"decisions": reply.decisions})]
        if result == VerifyResult.WRONG:
            return [OutMessage(f"That code didn't match. You have {self.otp.attempts_left(rid)} "
                               f"tr{'y' if self.otp.attempts_left(rid) == 1 else 'ies'} left.",
                               buttons=[("resend_otp", "Resend code")])]
        if result == VerifyResult.EXPIRED:
            return [OutMessage("That code has expired.", buttons=[("resend_otp", "Resend code")])]
        conv.awaiting_code_for = None
        self.gateway.reject(self.tenant_id, rid, approver="otp-service", reason="verification locked after "
                                                                              "too many wrong codes")
        events = _events()
        self.runtime.toolbox.ensure_ticket(conv.session, events, "Customer could not complete verification")
        t = events.ticket or {}
        return [OutMessage("For your security I've stopped this request after too many attempts. "
                           f"Our team will contact you{' (ticket ' + str(t['ticket_id']) + ')' if t else ''}.")]


def _events() -> Any:
    from verita_agent.toolbox import TurnEvents

    return TurnEvents()

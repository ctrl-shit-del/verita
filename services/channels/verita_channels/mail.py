"""Email channel: signed inbound webhook, sender authentication, threading, outbound replies.

Inbound mail arrives from the tenant's mail provider (SendGrid Inbound Parse, Mailgun Routes,
Postmark Inbound, SES via a small forwarder) normalised to one JSON shape and signed:

    X-Verita-Timestamp: unix seconds
    X-Verita-Signature: hex HMAC-SHA256(secret, f"{timestamp}.{raw body}")

    {"message_id", "from", "to", "subject", "text", "in_reply_to"?, "references"?: [...],
     "auth": {"dkim": "pass", "dkim_domain": "example.com", "spf": "pass", "dmarc": "pass"}}

The From header is easy to forge, so a sender only gets account access when the provider reports
DMARC pass, or a DKIM pass from the sender's own domain. Anyone else gets general help only.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import re
import smtplib
import threading
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any, Protocol

MAX_SKEW_S = 300
_QUOTE_HEADER = re.compile(r"^\s*(On .+wrote:|-----Original Message-----|From: .+|Sent from my .+)\s*$",
                           re.IGNORECASE)


def sign_inbound(raw: bytes, secret: str, timestamp: int | None = None) -> tuple[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    mac = hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return ts, mac


def verify_inbound(raw: bytes, timestamp: str | None, signature: str | None, secret: str,
                   now: float | None = None) -> bool:
    if not timestamp or not signature or not timestamp.isdigit():
        return False
    if abs((now if now is not None else time.time()) - int(timestamp)) > MAX_SKEW_S:
        return False  # stale or future-dated: blocks replays of a captured request
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def strip_quoted(text: str) -> str:
    """Keep only what the sender wrote this time: drop quoted history and signatures below it."""
    kept = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if _QUOTE_HEADER.match(line) or line.strip() == "--":
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


def sender_authenticated(from_addr: str, auth: dict[str, Any]) -> bool:
    if str(auth.get("dmarc", "")).lower() == "pass":
        return True
    dkim_domain = str(auth.get("dkim_domain", "")).lower()
    domain = _domain(from_addr)
    aligned = bool(dkim_domain) and (domain == dkim_domain or domain.endswith("." + dkim_domain))
    return str(auth.get("dkim", "")).lower() == "pass" and aligned


@dataclass
class InboundEmail:
    message_id: str
    from_addr: str
    subject: str
    text: str
    authenticated: bool
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)


def parse_inbound(raw: bytes) -> InboundEmail:
    doc = json.loads(raw)
    _, addr = parseaddr(str(doc.get("from", "")))
    addr = addr.strip().lower()
    if not addr or "@" not in addr:
        raise ValueError("missing sender address")
    message_id = str(doc.get("message_id") or "").strip()
    if not message_id:
        raise ValueError("missing message id")
    return InboundEmail(message_id=message_id, from_addr=addr, subject=str(doc.get("subject", ""))[:300],
                        text=strip_quoted(str(doc.get("text", "")))[:8000],
                        authenticated=sender_authenticated(addr, doc.get("auth") or {}),
                        in_reply_to=str(doc.get("in_reply_to") or ""),
                        references=[str(r) for r in (doc.get("references") or [])][:20])


# ---- threads ---------------------------------------------------------------------------
@dataclass
class Thread:
    subject: str = ""
    last_message_id: str = ""
    references: list[str] = field(default_factory=list)


class ThreadStore(Protocol):
    def get(self, address: str) -> Thread: ...

    def put(self, address: str, thread: Thread) -> None: ...

    def seen(self, message_id: str) -> bool:
        """Record a message id; True if it was already handled (providers retry deliveries)."""


class InMemoryThreadStore:
    def __init__(self) -> None:
        self._threads: dict[str, Thread] = {}
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def get(self, address: str) -> Thread:
        with self._lock:
            t = self._threads.get(address)
            return Thread(t.subject, t.last_message_id, list(t.references)) if t else Thread()

    def put(self, address: str, thread: Thread) -> None:
        with self._lock:
            self._threads[address] = Thread(thread.subject, thread.last_message_id, list(thread.references[-20:]))

    def seen(self, message_id: str) -> bool:
        with self._lock:
            if message_id in self._seen:
                return True
            self._seen.add(message_id)
            return False


def remember_inbound(threads: ThreadStore, msg: InboundEmail) -> None:
    t = threads.get(msg.from_addr)
    refs = [*t.references, *[r for r in msg.references if r not in t.references]]
    if msg.message_id not in refs:
        refs.append(msg.message_id)
    subject = t.subject or msg.subject  # one thread per sender keeps its first subject
    threads.put(msg.from_addr, Thread(subject, msg.message_id, refs))


# ---- sending ---------------------------------------------------------------------------
class EmailSender(Protocol):
    def send(self, *, to: str, subject: str, text: str, in_reply_to: str, references: list[str]) -> str:
        """Send and return the new Message-ID."""


@dataclass
class SentEmail:
    to: str
    subject: str
    text: str
    in_reply_to: str
    references: list[str]
    message_id: str


class MockEmailSender:
    def __init__(self, domain: str = "mail.verita.test") -> None:
        self.sent: list[SentEmail] = []
        self._ids = itertools.count(1)
        self.domain = domain

    def send(self, *, to: str, subject: str, text: str, in_reply_to: str, references: list[str]) -> str:
        mid = f"<verita-{next(self._ids)}@{self.domain}>"
        self.sent.append(SentEmail(to, subject, text, in_reply_to, list(references), mid))
        return mid

    def to(self, address: str) -> list[SentEmail]:
        return [m for m in self.sent if m.to == address]


class SmtpEmailSender:
    """Plain SMTP with STARTTLS (works with SES, SendGrid, Postmark SMTP endpoints)."""

    def __init__(self, host: str, port: int, username: str, password: str, from_addr: str) -> None:
        self.host, self.port, self.username, self.password, self.from_addr = host, port, username, password, from_addr

    def send(self, *, to: str, subject: str, text: str, in_reply_to: str, references: list[str]) -> str:
        msg = EmailMessage()
        mid = make_msgid(domain=_domain(self.from_addr))
        msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = self.from_addr, to, subject, mid
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = " ".join(references)
        msg.set_content(text)
        with smtplib.SMTP(self.host, self.port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(self.username, self.password)
            smtp.send_message(msg)
        return mid


class EmailOutbox:
    """Replies in the customer's thread (Re: subject, In-Reply-To, References)."""

    def __init__(self, sender: EmailSender, threads: ThreadStore, *, brand: str) -> None:
        self.sender, self.threads, self.brand = sender, threads, brand

    def deliver(self, user_key: str, message: Any, *, proactive: bool = False) -> None:
        t = self.threads.get(user_key)
        base = t.subject or f"Your request with {self.brand}"
        subject = base if base.lower().startswith("re:") else f"Re: {base}"
        text = message.text
        if message.buttons:
            text += "\n\nYou can reply with: " + " / ".join(title for _, title in message.buttons)
        text += f"\n\n— {self.brand} support"
        mid = self.sender.send(to=user_key, subject=subject, text=text, in_reply_to=t.last_message_id,
                               references=t.references)
        self.threads.put(user_key, Thread(t.subject or base, t.last_message_id or mid, [*t.references, mid]))

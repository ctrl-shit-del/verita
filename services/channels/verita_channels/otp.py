"""Step-up verification by one-time code, handled entirely outside the model.

The code goes to the phone on file through an SMS sender (never through the model, never
into the conversation transcript). Codes are stored as salted hashes, expire after five
minutes, and lock after three wrong attempts.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from typing import Protocol

from .stores import Challenge, InMemoryOtpStore, OtpStore

CODE_TTL_SECONDS = 300
MAX_ATTEMPTS = 3


class SmsError(Exception):
    """The message was not accepted. Never carries the message text or the phone number."""


class SmsSender(Protocol):
    def send(self, phone: str, text: str) -> None:
        """Raises SmsError when the provider doesn't accept the message."""


class RecordingSms:
    """Development SMS sender: records messages instead of sending them."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, phone: str, text: str) -> None:
        self.sent.append((phone, text))

    def last_code(self, phone: str) -> str:
        for p, text in reversed(self.sent):
            if p == phone:
                return "".join(ch for ch in text if ch.isdigit())[:6]
        raise LookupError(phone)


class VerifyResult:
    OK = "ok"
    WRONG = "wrong"
    EXPIRED = "expired"
    LOCKED = "locked"
    NONE = "none"


class OtpService:
    def __init__(self, sms: SmsSender, *, store: OtpStore | None = None, clock: Callable[[], float] = time.time,
                 brand: str = "Verita") -> None:
        self._sms = sms
        self._store: OtpStore = store or InMemoryOtpStore()
        self._clock = clock
        self._brand = brand

    def issue(self, request_id: str, phone: str) -> None:
        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_bytes(16)
        challenge = Challenge(phone=phone, salt=salt.hex(), digest=self._hash(code, salt).hex(),
                              expires=self._clock() + CODE_TTL_SECONDS)
        self._store.transact(request_id, lambda _old: (challenge, None))
        self._sms.send(phone, f"{code} is your {self._brand} verification code. It expires in 5 minutes. "
                              "Never share it with anyone.")

    def verify(self, request_id: str, code: str) -> str:
        now = self._clock()

        def step(ch: Challenge | None) -> tuple[Challenge | None, str]:
            if ch is None:
                return None, VerifyResult.NONE
            if now > ch.expires:
                return None, VerifyResult.EXPIRED
            if ch.attempts >= MAX_ATTEMPTS:
                return ch, VerifyResult.LOCKED
            ch.attempts += 1
            if hmac.compare_digest(bytes.fromhex(ch.digest), self._hash(code.strip(), bytes.fromhex(ch.salt))):
                return None, VerifyResult.OK
            return ch, VerifyResult.LOCKED if ch.attempts >= MAX_ATTEMPTS else VerifyResult.WRONG

        return self._store.transact(request_id, step)

    def attempts_left(self, request_id: str) -> int:
        return self._store.transact(request_id, lambda ch: (ch, 0 if ch is None else MAX_ATTEMPTS - ch.attempts))

    @staticmethod
    def _hash(code: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", code.encode(), salt, 50_000)

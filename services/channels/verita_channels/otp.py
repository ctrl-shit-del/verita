"""Step-up verification by one-time code, handled entirely outside the model.

The code goes to the phone on file through an SMS sender (never through the model, never
into the conversation transcript). Codes are stored as salted hashes, expire after five
minutes, and lock after three wrong attempts.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

CODE_TTL_SECONDS = 300
MAX_ATTEMPTS = 3


class SmsSender(Protocol):
    def send(self, phone: str, text: str) -> None: ...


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


@dataclass
class _Challenge:
    phone: str
    salt: bytes
    digest: bytes
    expires: float
    attempts: int = 0


class VerifyResult:
    OK = "ok"
    WRONG = "wrong"
    EXPIRED = "expired"
    LOCKED = "locked"
    NONE = "none"


class OtpService:
    def __init__(self, sms: SmsSender, *, clock: Callable[[], float] = time.time, brand: str = "Verita") -> None:
        self._sms = sms
        self._clock = clock
        self._brand = brand
        self._active: dict[str, _Challenge] = {}  # keyed by the request being verified
        self._lock = threading.Lock()

    def issue(self, request_id: str, phone: str) -> None:
        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_bytes(16)
        with self._lock:
            self._active[request_id] = _Challenge(phone, salt, self._hash(code, salt),
                                                  self._clock() + CODE_TTL_SECONDS)
        self._sms.send(phone, f"{code} is your {self._brand} verification code. It expires in 5 minutes. "
                              "Never share it with anyone.")

    def verify(self, request_id: str, code: str) -> str:
        with self._lock:
            ch = self._active.get(request_id)
            if ch is None:
                return VerifyResult.NONE
            if self._clock() > ch.expires:
                del self._active[request_id]
                return VerifyResult.EXPIRED
            if ch.attempts >= MAX_ATTEMPTS:
                return VerifyResult.LOCKED
            ch.attempts += 1
            if hmac.compare_digest(ch.digest, self._hash(code.strip(), ch.salt)):
                del self._active[request_id]
                return VerifyResult.OK
            return VerifyResult.LOCKED if ch.attempts >= MAX_ATTEMPTS else VerifyResult.WRONG

    def attempts_left(self, request_id: str) -> int:
        ch = self._active.get(request_id)
        return 0 if ch is None else MAX_ATTEMPTS - ch.attempts

    @staticmethod
    def _hash(code: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", code.encode(), salt, 50_000)

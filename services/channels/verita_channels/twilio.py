"""Twilio Programmable Messaging: sends the one-time codes.

The message text contains the code, so nothing here logs it, and errors carry only the HTTP status and
Twilio's numeric error code (Twilio's own error text can repeat the phone number).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping

import httpx

from .otp import SmsError

API = "https://api.twilio.com/2010-04-01"
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def e164(phone: str) -> str:
    """'919876500001' or '+91 98765 00001' -> '+919876500001'. The country code must be there."""
    number = "+" + re.sub(r"[\s().-]", "", phone).removeprefix("+")
    if not _E164.match(number):
        raise SmsError("phone number is not in international format")
    return number


class TwilioSmsSender:
    def __init__(self, account_sid: str, auth_token: str, from_number: str, *, client: httpx.Client | None = None,
                 max_attempts: int = 3, sleep: Callable[[float], None] = time.sleep, timeout: float = 10.0) -> None:
        self._url = f"{API}/Accounts/{account_sid}/Messages.json"
        self._auth = (account_sid, auth_token)
        self._from = from_number
        self._client = client or httpx.Client(timeout=timeout)
        self._max_attempts, self._sleep = max_attempts, sleep

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, client: httpx.Client | None = None) -> TwilioSmsSender:
        env = os.environ if env is None else env
        names = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM")
        missing = [n for n in names if not env.get(n, "").strip()]
        if missing:
            raise ValueError(f"Twilio needs {', '.join(missing)}")
        sid, token, sender = (env[n].strip() for n in names)
        return cls(sid, token, sender, client=client)

    def send(self, phone: str, text: str) -> None:
        form = {"To": e164(phone), "From": self._from, "Body": text}
        failure = ""
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = self._client.post(self._url, data=form, auth=self._auth)
            except httpx.TransportError as exc:
                failure = f"network: {type(exc).__name__}"
            else:
                if resp.is_success:
                    return
                failure = f"status {resp.status_code}{self._code(resp)}"
                if resp.status_code < 500:
                    raise SmsError(f"Twilio refused the message: {failure}")
            if attempt < self._max_attempts:  # a repeat carries the same code, so a duplicate SMS is harmless
                self._sleep(0.5 * 2 ** (attempt - 1))
        raise SmsError(f"Twilio failed after {self._max_attempts} attempts: {failure}")

    @staticmethod
    def _code(resp: httpx.Response) -> str:
        try:
            return f", code {int(resp.json()['code'])}"
        except (ValueError, KeyError, TypeError):
            return ""

"""Razorpay refunds.

- Auth: key id and key secret as HTTP basic auth.
- Amounts: Razorpay takes the smallest currency unit (paise). Verita policies and
  customers speak rupees, so this connector converts and rejects anything that is not a
  positive whole number of paise.
- Idempotency: every refund carries `X-Refund-Idempotency` (the gateway's idempotency key),
  so a retry after a timeout returns the original refund instead of creating a second one.
  Refunds cannot be cancelled once created, which is why this matters.
- Webhooks: `X-Razorpay-Signature` is HMAC-SHA256 of the raw body with the webhook secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import httpx

from verita_gateway import ExecutionResult, NotSent, PaidBack, ProviderCheck

from ..transport import NOT_SENT_ERRORS, TRANSPORT_ERRORS, refused

API_BASE = "https://api.razorpay.com"
_PAGE = 100  # the most Razorpay returns at once
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{10,}$")


class RazorpayError(Exception):
    pass


def to_paise(rupees: Any) -> int:
    try:
        value = Decimal(str(rupees))
    except (InvalidOperation, ValueError) as exc:
        raise RazorpayError(f"amount is not a number: {rupees!r}") from exc
    paise = (value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if paise <= 0:
        raise RazorpayError("refund amount must be positive")
    return int(paise)


def from_paise(paise: int) -> float:
    return paise / 100


def _reason(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"]["description"])
    except (ValueError, KeyError, TypeError):
        return resp.text[:200]


class RazorpayRefundConnector:
    """Gateway connector for the `refund_payment` action."""

    def __init__(self, key_id: str, key_secret: str, *, base_url: str = API_BASE, client: httpx.Client | None = None,
                 speed: str = "optimum", max_attempts: int = 3, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 15.0, settlement_window: timedelta = timedelta(hours=48)) -> None:
        self.settlement_window = settlement_window  # after this, "no refund found" is worth telling the reviewers
        self._base = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        token = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        self._auth = f"Basic {token}"
        self._configured = bool(key_id and key_secret)
        self._speed = speed
        self._max_attempts = max_attempts
        self._sleep = sleep

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        if not self._configured:
            raise NotSent("razorpay keys are not configured")
        if action != "refund_payment":
            return ExecutionResult(ok=False, error=f"unsupported action {action}")
        if not _IDEMPOTENCY_KEY.match(idempotency_key):
            return ExecutionResult(ok=False, error="idempotency key must be 10+ chars of [A-Za-z0-9_-]")
        try:
            body = {"amount": to_paise(args.get("amount")), "speed": self._speed,
                    "notes": {"verita_request": idempotency_key}}
        except RazorpayError as exc:
            return ExecutionResult(ok=False, error=str(exc))
        payment_id = str(args.get("payment_id", ""))
        if not re.fullmatch(r"pay_[A-Za-z0-9]+", payment_id):
            return ExecutionResult(ok=False, error="invalid payment id")

        headers = {"Authorization": self._auth, "Content-Type": "application/json",
                   "X-Refund-Idempotency": idempotency_key}
        url = f"{self._base}/v1/payments/{payment_id}/refund"
        last, unsure = "", False  # unsure: an attempt may have created the refund
        for attempt in range(1, self._max_attempts + 1):  # safe to repeat: same idempotency key
            try:
                resp = self._client.post(url, json=body, headers=headers)
            except NOT_SENT_ERRORS as exc:
                last = f"no connection: {type(exc).__name__}"
            except TRANSPORT_ERRORS as exc:
                last, unsure = f"network: {type(exc).__name__}", True
            else:
                if resp.status_code == 200:
                    r = resp.json()
                    return ExecutionResult(ok=True, reference=str(r["id"]), detail={
                        "status": r.get("status"), "amount": from_paise(int(r.get("amount", 0))),
                        "speed_requested": r.get("speed_requested"), "payment_id": r.get("payment_id")})
                last = f"http {resp.status_code}"
                if resp.status_code != 429 and refused(resp.status_code):
                    return self._unclear(action, args, idempotency_key, f"razorpay_rejected: {_reason(resp)}", unsure)
                unsure = unsure or resp.status_code != 429
            self._sleep(min(2 ** attempt, 20))
        return self._unclear(action, args, idempotency_key,
                             f"razorpay_unavailable after {self._max_attempts} attempts: {last}", unsure)

    def _unclear(self, action: str, args: dict[str, Any], idempotency_key: str, error: str,
                 unsure: bool) -> ExecutionResult:
        """No attempt was confirmed. If one may have worked, ask Razorpay before calling the outcome unknown."""
        found = None
        if unsure:
            try:
                found = self.check(action, args, idempotency_key)
            except Exception:  # an unreadable answer is no answer
                found = None
        if found is not None and found.reference:  # the refund exists, so its own status decides
            return ExecutionResult(ok=bool(found.found), reference=found.reference if found.found else None,
                                   error=None if found.found else f"razorpay refund {found.reference} failed",
                                   detail={"status": found.detail, "confirmed_by": "status check"})
        # "No refund yet" isn't proof: an attempt that timed out can still be on its way.
        return ExecutionResult(ok=False, error=error, outcome_unknown=unsure)

    def check(self, action: str, args: dict[str, Any], idempotency_key: str) -> ProviderCheck | None:
        """Look for the refund this attempt would have created, by the key stored in its notes. Read only."""
        payment_id = str(args.get("payment_id", ""))
        if action != "refund_payment" or not re.fullmatch(r"pay_[A-Za-z0-9]+", payment_id):
            return None
        try:
            resp = self._client.get(f"{self._base}/v1/payments/{payment_id}/refunds", params={"count": _PAGE},
                                    headers={"Authorization": self._auth})
        except TRANSPORT_ERRORS as exc:
            return ProviderCheck(found=None, detail=f"network: {type(exc).__name__}")
        if resp.status_code != 200:
            return ProviderCheck(found=None, detail=f"http {resp.status_code}")
        items = resp.json().get("items", [])
        for r in items:
            notes = r.get("notes")  # Razorpay sends [] when there are none
            if isinstance(notes, dict) and notes.get("verita_request") == idempotency_key:
                failed = r.get("status") == "failed"  # created, but the bank refused it: no money moved
                return ProviderCheck(found=not failed, reference=str(r["id"]), detail=str(r.get("status", "")))
        if len(items) >= _PAGE:
            return ProviderCheck(found=None, detail="too many refunds on this payment to be sure")
        return ProviderCheck(found=False, detail="no refund with this request's key")

    def paid_back(self, action: str, payment_id: str) -> list[PaidBack]:
        """Every refund Razorpay has for a payment, except failed ones. Raises when the list can't be read in full."""
        if action != "refund_payment" or not re.fullmatch(r"pay_[A-Za-z0-9]+", payment_id):
            return []  # no such payment there
        resp = self._client.get(f"{self._base}/v1/payments/{payment_id}/refunds", params={"count": _PAGE},
                                headers={"Authorization": self._auth})
        if resp.status_code != 200:
            raise RazorpayError(f"could not list refunds: http {resp.status_code}")
        items = resp.json()["items"]
        if len(items) >= _PAGE:
            raise RazorpayError("too many refunds on this payment to be sure")
        out = []
        for r in items:
            if r.get("status") != "failed":
                notes = r.get("notes")
                key = notes.get("verita_request") if isinstance(notes, dict) else None
                out.append(PaidBack(from_paise(int(r["amount"])), key))
        return out


# ---- webhooks ----------------------------------------------------------------------------

def sign_webhook(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def verify_webhook(raw_body: bytes, signature: str | None, secret: str) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign_webhook(raw_body, secret), signature)


@dataclass(frozen=True)
class RefundEvent:
    event: str  # refund.created | refund.processed | refund.failed | refund.speed_changed
    refund_id: str
    payment_id: str
    amount: float  # rupees
    status: str
    speed_processed: str | None


REFUND_EVENTS = {"refund.created", "refund.processed", "refund.failed", "refund.speed_changed"}


def parse_refund_event(raw_body: bytes) -> RefundEvent | None:
    doc = json.loads(raw_body)
    if doc.get("event") not in REFUND_EVENTS:
        return None
    r = doc["payload"]["refund"]["entity"]
    return RefundEvent(event=doc["event"], refund_id=str(r["id"]), payment_id=str(r.get("payment_id", "")),
                       amount=from_paise(int(r.get("amount", 0))), status=str(r.get("status", "")),
                       speed_processed=r.get("speed_processed"))


def customer_message(ev: RefundEvent) -> str | None:
    """What the customer is told for each refund state. Never 'refunded' before it is processed."""
    amt = f"Rs {ev.amount:,.0f}" if ev.amount.is_integer() else f"Rs {ev.amount:,.2f}"
    if ev.event == "refund.processed":
        return f"Your refund of {amt} has been processed. It should reflect in your account shortly."
    if ev.event == "refund.speed_changed":
        return (f"Update on your refund of {amt}: an instant refund wasn't possible, so it will reach your "
                f"account in 5-7 working days.")
    if ev.event == "refund.failed":
        return (f"Your refund of {amt} couldn't be completed by the bank. Our team has been alerted and will "
                f"sort this out with you.")
    return None  # refund.created: the customer was already told it was initiated

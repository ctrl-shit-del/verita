"""Connections to the systems that actually move money or hold disputes.

- `DisputePortal` (portals.py): the network's or a partner bank's dispute system. Verita raises and follows cases
  there instead of running a separate ticket silo.
- `PaymentOps`: the institution's own back office that posts reversals and compensation credits.

`PaymentOps` is mocked here; a real back office implements the same small interface.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

from verita_gateway import ExecutionResult, NotSent, ProviderCheck

from .portals import DisputePortal


class PaymentOps(Protocol):
    def reverse(self, *, utr: str, amount_paise: int, idempotency_key: str) -> str: ...

    def credit_compensation(self, *, utr: str, amount_rupees: int, payee: str, idempotency_key: str) -> str:
        """`payee` says whose account of this payment is credited: beneficiary, originator or account_holder."""
        ...

    # Raise verita_gateway.NotSent when nothing reached the back office. Any other error counts as "it may have posted".
    # Optional: `find_posting(idempotency_key) -> str | None`, the posting made for that key. With it, the workspace
    # can check an unclear outcome with the back office.


@dataclass
class MockPaymentOps:
    """Posts reversals and credits; also writes the reversal into the ledger feed so the next
    reconciliation sees the money back (the way a real core-banking posting would)."""

    on_reversal: Any = None  # callable(utr, amount_paise, posting_id)
    reversals: dict[str, dict[str, Any]] = field(default_factory=dict)
    credits: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def reverse(self, *, utr: str, amount_paise: int, idempotency_key: str) -> str:
        with self._lock:
            if idempotency_key in self.reversals:
                return str(self.reversals[idempotency_key]["posting_id"])
            posting = f"REV-{next(self._ids):06d}"
            self.reversals[idempotency_key] = {"utr": utr, "amount_paise": amount_paise, "posting_id": posting}
        if self.on_reversal:
            self.on_reversal(utr, amount_paise, posting)
        return posting

    def credit_compensation(self, *, utr: str, amount_rupees: int, payee: str, idempotency_key: str) -> str:
        with self._lock:
            if idempotency_key not in self.credits:
                self.credits[idempotency_key] = {"utr": utr, "amount_rupees": amount_rupees, "payee": payee,
                                                 "posting_id": f"CMP-{next(self._ids):06d}"}
            return str(self.credits[idempotency_key]["posting_id"])

    def find_posting(self, idempotency_key: str) -> str | None:
        with self._lock:
            made = self.reversals.get(idempotency_key) or self.credits.get(idempotency_key)
        return str(made["posting_id"]) if made else None


class DisputeConnector:
    """Gateway connector for the dispute actions. Runs only with a valid decision token."""

    PORTAL_ACTIONS = ("raise_partner_dispute", "respond_partner_dispute", "close_partner_dispute")
    ACTIONS = ("reverse_payment", "reject_dispute", "pay_compensation", *PORTAL_ACTIONS)

    def __init__(self, ops: PaymentOps, portal: DisputePortal, *,
                 settlement_window: timedelta = timedelta(hours=48)) -> None:
        self.ops, self.portal, self.settlement_window = ops, portal, settlement_window

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        # Bad arguments fail here, before anything is sent. An error from the back office or the portal is left to
        # the gateway: the money may have moved, so a person has to check.
        try:
            on_portal = action in {"respond_partner_dispute", "close_partner_dispute"}
            number = str(args["reference"]) if on_portal else ""
            utr = "" if action == "reject_dispute" or on_portal else str(args["utr"])
            paise = int(args["amount_paise"]) if action == "reverse_payment" else 0
            rupees = int(args["amount_rupees"]) if action == "pay_compensation" else 0
            payee = str(args["payee"]) if action == "pay_compensation" else ""
            rail = str(args["rail"]) if action == "raise_partner_dispute" else ""
            case_id = str(args["case_id"]) if action == "reject_dispute" else ""
        except (KeyError, TypeError, ValueError) as exc:
            raise NotSent(f"bad arguments: {type(exc).__name__}") from exc
        if action == "reverse_payment":
            ref = self.ops.reverse(utr=utr, amount_paise=paise, idempotency_key=idempotency_key)
        elif action == "pay_compensation":
            ref = self.ops.credit_compensation(utr=utr, amount_rupees=rupees, payee=payee,
                                               idempotency_key=idempotency_key)
        elif action == "raise_partner_dispute":
            ref = self.portal.raise_complaint(utr=utr, rail=rail, amount_paise=args.get("amount_paise"),
                                              reason=str(args.get("reason", "")),
                                              idempotency_key=idempotency_key).reference
        elif action == "respond_partner_dispute":
            ref = self.portal.respond(number, text=str(args["text"]), idempotency_key=idempotency_key).reference
        elif action == "close_partner_dispute":
            ref = self.portal.close(number, reason=str(args["reason"]), idempotency_key=idempotency_key).reference
        elif action == "reject_dispute":
            ref = f"closed:{case_id}"
        else:
            return ExecutionResult(ok=False, error=f"unknown action {action}")
        return ExecutionResult(ok=True, reference=ref)

    def check(self, action: str, args: dict[str, Any], idempotency_key: str) -> ProviderCheck | None:
        if action in self.PORTAL_ACTIONS:
            look = getattr(self.portal, "find", None)
            if look is None:
                return None
            made = look(idempotency_key, str(args.get("utr", "")))
            return ProviderCheck(found=made is not None, reference=made.reference if made else None,
                                 detail=made.status.value if made else "the portal has nothing with this request's key")
        find = getattr(self.ops, "find_posting", None)
        if find is None or action not in {"reverse_payment", "pay_compensation"}:
            return None
        posting = find(idempotency_key)
        return ProviderCheck(found=posting is not None, reference=posting,
                             detail="" if posting else "no posting with this request's key")

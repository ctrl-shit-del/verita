"""Connections to the systems that actually move money or hold disputes.

- `DisputePortal`: the network or partner-bank dispute system (NPCI UDIR for UPI, a sponsor bank's
  ODR desk). Verita raises and tracks cases there instead of running a separate ticket silo.
- `PaymentOps`: the institution's own back office that posts reversals and compensation credits.

Both are mocked here; real adapters implement the same small interfaces.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

from verita_gateway import ExecutionResult


class DisputePortal(Protocol):
    def raise_case(self, *, utr: str, rail: str, amount_paise: int | None, reason: str) -> str: ...

    def status(self, reference: str) -> str: ...


class PaymentOps(Protocol):
    def reverse(self, *, utr: str, amount_paise: int, idempotency_key: str) -> str: ...

    def credit_compensation(self, *, utr: str, amount_rupees: int, idempotency_key: str) -> str: ...


@dataclass
class MockDisputePortal:
    raised: dict[str, dict[str, Any]] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def raise_case(self, *, utr: str, rail: str, amount_paise: int | None, reason: str) -> str:
        existing = next((ref for ref, c in self.raised.items() if c["utr"] == utr and c["status"] == "open"), None)
        if existing:
            return existing  # portals reject duplicates; chase the open one instead
        ref = f"UDIR-{next(self._ids):06d}"
        self.raised[ref] = {"utr": utr, "rail": rail, "amount_paise": amount_paise, "reason": reason,
                            "status": "open"}
        return ref

    def status(self, reference: str) -> str:
        return str(self.raised.get(reference, {}).get("status", "unknown"))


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

    def credit_compensation(self, *, utr: str, amount_rupees: int, idempotency_key: str) -> str:
        with self._lock:
            if idempotency_key not in self.credits:
                self.credits[idempotency_key] = {"utr": utr, "amount_rupees": amount_rupees,
                                                 "posting_id": f"CMP-{next(self._ids):06d}"}
            return str(self.credits[idempotency_key]["posting_id"])


class DisputeConnector:
    """Gateway connector for the dispute actions. Runs only with a valid decision token."""

    ACTIONS = ("reverse_payment", "reject_dispute", "raise_partner_dispute", "pay_compensation")

    def __init__(self, ops: PaymentOps, portal: DisputePortal) -> None:
        self.ops, self.portal = ops, portal

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        try:
            if action == "reverse_payment":
                ref = self.ops.reverse(utr=str(args["utr"]), amount_paise=int(args["amount_paise"]),
                                       idempotency_key=idempotency_key)
            elif action == "pay_compensation":
                ref = self.ops.credit_compensation(utr=str(args["utr"]), amount_rupees=int(args["amount_rupees"]),
                                                   idempotency_key=idempotency_key)
            elif action == "raise_partner_dispute":
                ref = self.portal.raise_case(utr=str(args["utr"]), rail=str(args["rail"]),
                                             amount_paise=args.get("amount_paise"), reason=str(args.get("reason", "")))
            elif action == "reject_dispute":
                ref = f"closed:{args['case_id']}"
            else:
                return ExecutionResult(ok=False, error=f"unknown action {action}")
        except Exception as exc:
            return ExecutionResult(ok=False, error=str(exc))
        return ExecutionResult(ok=True, reference=ref)

"""Razorpay as a reconciliation source. Read only: this module can only send GET requests.

A pull reads the API's pages into one JSON-lines snapshot, which the file parsers in verita_disputes read like any
other file, so a finding can point at a line and the snapshot's SHA-256. The same data gives the same bytes, so loading
an unchanged pull again does nothing.

- Personal fields (email, phone, card, UPI id) are dropped before anything is written.
- 429, 5xx and network trouble back off with jitter. If that isn't enough the pull stops with `Interrupted` and keeps
  what it has: call `run` with the same pull to carry on from the page it was on.
- `to` is fixed when the pull starts, so payments made meanwhile can't shift the pages.

Checked against https://razorpay.com/docs/api/ on 26 December 2026: payments and refunds return at most 100 items at
once, the settlement report 1,000; `skip` moves the page; no page says how many items there are in all.
"""

from __future__ import annotations

import base64
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..transport import TRANSPORT_ERRORS

API_BASE = "https://api.razorpay.com"
PAGE = 100
RECON_PAGE = 1000
PAYMENT_ID = re.compile(r"pay_[A-Za-z0-9]+")
_RETRY = {429, 500, 502, 503, 504}

Item = dict[str, Any]


class RazorpayError(Exception):
    pass


class Interrupted(RazorpayError):
    """Razorpay kept refusing or failing. What was read so far is kept, so the same pull can be run again."""


_PAYMENT = ("id", "entity", "amount", "currency", "status", "method", "order_id", "amount_refunded", "refund_status",
            "captured", "international", "created_at", "error_code", "error_reason")
_REFUND = ("id", "entity", "amount", "currency", "payment_id", "status", "speed_requested", "speed_processed",
           "created_at")
_RECON = ("entity_id", "type", "debit", "credit", "amount", "currency", "fee", "tax", "on_hold", "settled",
          "created_at", "settled_at", "settlement_id", "settlement_utr", "payment_id", "order_id", "method")
_SETTLEMENT = ("id", "entity", "amount", "status", "fees", "tax", "utr", "created_at")
_BANK_REFS = ("rrn", "arn", "utr", "bank_transaction_id", "upi_transaction_id")


def clean(item: Item) -> Item:
    """Only the fields reconciliation needs. Everything about the person is left out."""
    fields = {"payment": _PAYMENT, "refund": _REFUND, "settlement": _SETTLEMENT}.get(str(item.get("entity")), _RECON)
    out = {k: item[k] for k in fields if k in item}
    bank = item.get("acquirer_data")  # an empty list when there is none
    if isinstance(bank, dict):
        out["acquirer_data"] = {k: bank[k] for k in _BANK_REFS if bank.get(k)}
    notes = item.get("notes")
    if isinstance(notes, dict) and notes.get("verita_request"):
        out["notes"] = {"verita_request": str(notes["verita_request"])}
    return out


@dataclass
class Listing:
    """One paged list, and how far it has been read."""

    path: str
    params: dict[str, Any] = field(default_factory=dict)
    size: int = PAGE
    skip: int = 0
    items: dict[str, Item] = field(default_factory=dict)
    done: bool = False


@dataclass
class Pull:
    """Payments and refunds created between two moments (Unix seconds), plus what they refer to outside them."""

    start: int
    end: int
    payments: Listing
    refunds: Listing
    looked_up: dict[str, Item] = field(default_factory=dict)  # payments outside the window that a refund belongs to
    per_payment: dict[str, Listing] = field(default_factory=dict)


@dataclass
class SettlementPull:
    day: str  # yyyy-mm-dd
    lines: Listing
    payments: dict[str, Item] = field(default_factory=dict)
    settlements: dict[str, Item] = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    name: str
    data: bytes


def snapshot_lines(what: str, items: list[Item], **about: Any) -> bytes:
    head = {"entity": f"verita.razorpay.{what}", "version": "1", **about}
    return "\n".join(json.dumps(x, sort_keys=True, separators=(",", ":")) for x in [head, *items]).encode()


class RazorpayReader:
    def __init__(self, key_id: str, key_secret: str, *, base_url: str = API_BASE, client: httpx.Client | None = None,
                 page: int = PAGE, recon_page: int = RECON_PAGE, max_attempts: int = 5,
                 sleep: Callable[[float], None] = time.sleep, jitter: Callable[[], float] = random.random,
                 timeout: float = 15.0, match_on_payment_id: bool = False) -> None:
        """`match_on_payment_id`: test mode doesn't always give a payment an RRN. Its snapshots then say that such a
        payment goes by its payment id. Refused for live keys, where a missing RRN needs a person."""
        if match_on_payment_id and not key_id.startswith("rzp_test_"):
            raise ValueError("matching on the payment id is only for test keys")
        self._head = {"match_on": "payment_id"} if match_on_payment_id else {}
        self._base = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._auth = "Basic " + base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        self._page, self._recon_page, self._max_attempts = page, recon_page, max_attempts
        self._sleep, self._jitter = sleep, jitter

    # ---- one request, one list ----------------------------------------------------------
    def get(self, path: str, params: dict[str, Any] | None = None) -> Item:
        last = ""
        for attempt in range(1, self._max_attempts + 1):
            wait = min(2.0 ** (attempt - 1), 30.0)
            try:
                resp = self._client.get(f"{self._base}{path}", params=params or {},
                                        headers={"Authorization": self._auth})
            except TRANSPORT_ERRORS as exc:
                last = f"network: {type(exc).__name__}"
            else:
                if resp.status_code == 200:
                    try:
                        doc = resp.json()
                    except ValueError as exc:
                        raise RazorpayError(f"{path}: the answer isn't JSON") from exc
                    if not isinstance(doc, dict):
                        raise RazorpayError(f"{path}: unexpected answer")
                    return doc
                last = f"http {resp.status_code}"
                if resp.status_code not in _RETRY:
                    raise RazorpayError(f"{path}: {last}")
                asked = resp.headers.get("Retry-After", "")  # undocumented, but the polite thing to honour
                wait = max(wait, min(float(asked), 60.0)) if asked.isdigit() else wait
            if attempt < self._max_attempts:
                self._sleep(wait * (1 + self._jitter()))
        raise Interrupted(f"{path}: gave up after {self._max_attempts} attempts ({last})")

    def read(self, listing: Listing) -> list[Item]:
        """Every item of a list, from wherever it was left. Raises rather than return an incomplete list."""
        while not listing.done:
            doc = self.get(listing.path, {**listing.params, "count": listing.size, "skip": listing.skip})
            items = doc.get("items")
            if not isinstance(items, list):
                raise RazorpayError(f"{listing.path}: no items in the answer")
            before = len(listing.items)
            for x in items:
                listing.items[str(x.get("id") or f"{x['type']}:{x['entity_id']}")] = x
            if len(items) < listing.size:
                listing.done = True
            elif len(listing.items) == before:
                raise RazorpayError(f"{listing.path}: the same page came back twice")
            listing.skip += len(items)
        return list(listing.items.values())

    # ---- what the cumulative rule needs ---------------------------------------------------
    def payment(self, payment_id: str) -> Item:
        if not PAYMENT_ID.fullmatch(payment_id):
            raise RazorpayError("invalid payment id")
        return self.get(f"/v1/payments/{payment_id}")

    def _refunds_listing(self, payment_id: str) -> Listing:
        if not PAYMENT_ID.fullmatch(payment_id):
            raise RazorpayError("invalid payment id")
        return Listing(f"/v1/payments/{payment_id}/refunds", size=self._page)

    def refunds_of(self, payment_id: str) -> list[Item]:
        """Every refund of one payment, in any state."""
        return self.read(self._refunds_listing(payment_id))

    # ---- payments and refunds -------------------------------------------------------------
    def start(self, start: int, end: int) -> Pull:
        window = {"from": start, "to": end}
        return Pull(start, end, Listing("/v1/payments", dict(window), self._page),
                    Listing("/v1/refunds", dict(window), self._page))

    def run(self, pull: Pull) -> Snapshot:
        payments = {str(p["id"]): p for p in self.read(pull.payments)}
        refunds = {str(r["id"]): r for r in self.read(pull.refunds)}
        for payment_id in sorted({str(r["payment_id"]) for r in refunds.values()} - set(payments)):
            if payment_id not in pull.looked_up:
                pull.looked_up[payment_id] = self.payment(payment_id)
        payments.update(pull.looked_up)
        for payment_id, p in sorted(payments.items()):  # refunds made after the window, or missing from the list
            known = sum(int(r["amount"]) for r in refunds.values()
                        if r["payment_id"] == payment_id and r.get("status") != "failed")
            if int(p.get("amount_refunded") or 0) != known:
                listing = pull.per_payment.setdefault(payment_id, self._refunds_listing(payment_id))
                refunds.update({str(r["id"]): r for r in self.read(listing)})
        by_time = [clean(x) for group in (payments, refunds)
                   for x in sorted(group.values(), key=lambda x: (int(x.get("created_at") or 0), str(x["id"])))]
        return Snapshot(f"razorpay_payments_{pull.start}_{pull.end}.jsonl",
                        snapshot_lines("payments", by_time, start=pull.start, end=pull.end, **self._head))

    # ---- settlements ------------------------------------------------------------------------
    def start_settlement(self, day: str) -> SettlementPull:
        year, month, dom = day.split("-")
        return SettlementPull(day, Listing("/v1/settlements/recon/combined",
                                           {"year": int(year), "month": int(month), "day": int(dom)},
                                           self._recon_page))

    def run_settlement(self, pull: SettlementPull) -> Snapshot:
        """The settlement report for one day, with the payments it names: only they carry the bank reference."""
        lines = [x for x in self.read(pull.lines) if x.get("type") in {"payment", "refund"}]
        for x in lines:
            payment_id = str(x.get("payment_id") or (x["entity_id"] if x["type"] == "payment" else ""))
            if PAYMENT_ID.fullmatch(payment_id) and payment_id not in pull.payments:
                pull.payments[payment_id] = self.payment(payment_id)
            settlement_id = str(x.get("settlement_id") or "")
            if re.fullmatch(r"setl_[A-Za-z0-9]+", settlement_id) and settlement_id not in pull.settlements:
                pull.settlements[settlement_id] = self.get(f"/v1/settlements/{settlement_id}")
        items = [clean(v) for _, v in sorted(pull.settlements.items())] \
            + [clean(v) for _, v in sorted(pull.payments.items())] \
            + [clean(x) for x in sorted(lines, key=lambda x: (str(x["type"]), str(x["entity_id"])))]
        return Snapshot(f"razorpay_recon_{pull.day}.jsonl", snapshot_lines("recon", items, day=pull.day, **self._head))

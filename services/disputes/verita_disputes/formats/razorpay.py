"""Razorpay snapshots, as written by verita_connectors.payments.razorpay_source (one JSON object per line).

- razorpay-api: payments and refunds -> gateway lines. A refund is a line of its own and never the payment's status.
- razorpay-recon: the settlement report -> settlement lines. A payment counts as credited to the merchant only once its
  settlement is processed; until then the line is skipped, because it says nothing final.

Both files also hold the payments that the other lines name, because only a payment carries the bank's reference (the
RRN for UPI and cards, the bank's own number for netbanking). A payment without one is quarantined, unless the snapshot
was made with test keys and says to go by the payment id ("match_on"). The RRN stays empty then: it is never made up.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

from ..models import SourceRecord
from ..parsers import BadRow, Kind, ParsedFile, Parser, SourceFile, rows_to_lines

PAYMENT_STATUS = {"captured": "success", "refunded": "success", "failed": "failed", "created": "pending",
                  "authorized": "pending", "pending": "pending"}
REFUND_STATUS = {"pending": "refund_pending", "processed": "refunded", "failed": "refund_failed"}


def _object(text: str) -> dict[str, Any]:
    try:
        r = json.loads(text)
    except ValueError as exc:
        raise BadRow("not valid JSON") from exc
    if not isinstance(r, dict):
        raise BadRow("not a JSON object")
    return r


def _paise(r: dict[str, Any], key: str = "amount") -> int:
    value = r[key]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BadRow(f"bad amount: {value!r}")
    if r.get("currency", "INR") != "INR":
        raise BadRow(f"not in rupees: {r['currency']!r}")
    return value


def _time(seconds: Any) -> str:
    if not seconds:
        return ""
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise BadRow(f"bad time: {seconds!r}")
    return datetime.fromtimestamp(seconds, UTC).isoformat()


class _Snapshot:
    kind: Kind
    version = "1"
    marker = ""

    def detect(self, file: SourceFile) -> float:
        first = next((t for _, t in file.lines() if t.strip()), "")
        try:
            head = _object(first)
        except BadRow:
            return 0.0
        return 1.0 if head.get("entity") == self.marker and head.get("version") == self.version else 0.0

    def _payments(self, file: SourceFile) -> dict[str, dict[str, Any]]:
        out = {}
        for _, text in file.lines():
            try:
                r = _object(text)
            except BadRow:
                continue  # it is quarantined where it is read
            if r.get("entity") == "payment":
                out[str(r.get("id"))] = r
        return out

    @staticmethod
    def _by_payment_id(file: SourceFile) -> bool:
        return _quiet(next((t for _, t in file.lines() if t.strip()), "")).get("match_on") == "payment_id"

    @staticmethod
    def _references(payment: dict[str, Any] | None, by_payment_id: bool) -> tuple[str, str]:
        if payment is None:
            raise BadRow("its payment isn't in the file")
        bank = payment.get("acquirer_data") or {}
        rrn = str(bank.get("rrn") or "")
        if by_payment_id and not rrn:
            return str(payment["id"]), ""
        return str(bank.get("arn") or bank.get("bank_transaction_id") or rrn), rrn

    def _rows(self, file: SourceFile, kind: Kind,
              read: Callable[[dict[str, Any], int], SourceRecord | None]) -> ParsedFile:
        body = [(n, t) for n, t in file.lines() if t.strip()][1:]

        def one(text: str, line: int) -> SourceRecord | None:
            return read(_object(text), line)

        return rows_to_lines(file, kind, [(n, t, partial(one, t, n)) for n, t in body])


class RazorpayApi(_Snapshot):
    kind = Kind.GATEWAY
    format_id = "razorpay-api"
    marker = "verita.razorpay.payments"

    def parse(self, file: SourceFile) -> ParsedFile:
        payments, by_id = self._payments(file), self._by_payment_id(file)

        def read(r: dict[str, Any], line: int) -> SourceRecord | None:
            common: dict[str, Any] = {"source": self.kind.value, "file": file.name, "line": line,
                                      "file_sha256": file.sha256}
            if r.get("entity") == "payment":
                status = PAYMENT_STATUS.get(str(r["status"]))
                if status is None:
                    raise BadRow(f"unknown payment status {r['status']!r}")
                utr, rrn = self._references(r, by_id)
                if not utr and not rrn and status != "success":
                    return None  # it never got as far as the bank, so no complaint can name it
                return SourceRecord(**common, utr=utr, rrn=rrn, amount_paise=_paise(r), status=status,
                                    at=_time(r.get("created_at")),
                                    raw={"payment_id": r["id"], "status": r["status"], "method": r.get("method"),
                                         "international": bool(r.get("international"))})
            if r.get("entity") == "refund":
                status = REFUND_STATUS.get(str(r["status"]))
                if status is None:
                    raise BadRow(f"unknown refund status {r['status']!r}")
                utr, rrn = self._references(payments.get(str(r["payment_id"])), by_id)
                bank = r.get("acquirer_data") or {}
                return SourceRecord(**common, utr=utr, rrn=rrn, amount_paise=_paise(r), status=status,
                                    at=_time(r.get("created_at")),
                                    raw={"payment_id": r["payment_id"], "refund_id": r["id"], "status": r["status"],
                                         "bank_reference": bank.get("arn") or bank.get("rrn") or bank.get("utr")})
            raise BadRow(f"unexpected entity {r.get('entity')!r}")

        return self._rows(file, self.kind, read)


class RazorpayRecon(_Snapshot):
    kind = Kind.SETTLEMENT
    format_id = "razorpay-recon"
    marker = "verita.razorpay.recon"

    def parse(self, file: SourceFile) -> ParsedFile:
        payments, by_id = self._payments(file), self._by_payment_id(file)
        paid_out = {str(r.get("id")) for _, t in file.lines() if '"settlement"' in t
                    and (r := _quiet(t)).get("entity") == "settlement" and r.get("status") == "processed"}

        def read(r: dict[str, Any], line: int) -> SourceRecord | None:
            if r.get("entity") in {"payment", "settlement"}:
                return None  # only here so the report's own lines can be matched
            what = r["type"]
            if what not in {"payment", "refund"}:
                return None  # transfers and adjustments aren't about one customer's payment
            if not r.get("settled") or r.get("on_hold") or str(r.get("settlement_id")) not in paid_out:
                return None  # not final yet
            payment_id = str(r.get("payment_id") or (r["entity_id"] if what == "payment" else ""))
            utr, rrn = self._references(payments.get(payment_id), by_id)
            raw = {"payment_id": payment_id, "settlement_id": r["settlement_id"],
                   "settlement_utr": r.get("settlement_utr")}
            if what == "refund":
                raw["refund_id"] = r["entity_id"]
            return SourceRecord(source=self.kind.value, utr=utr, rrn=rrn, amount_paise=_paise(r),
                                status="credited" if what == "payment" else "refunded", at=_time(r.get("settled_at")),
                                file=file.name, line=line, file_sha256=file.sha256, raw=raw)

        return self._rows(file, self.kind, read)


def _quiet(text: str) -> dict[str, Any]:
    try:
        return _object(text)
    except BadRow:
        return {}


RAZORPAY: list[Parser] = [RazorpayApi(), RazorpayRecon()]

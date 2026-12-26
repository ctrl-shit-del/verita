"""The sample layouts used by the demo and the tests. Realistic, but not any bank's official format."""

from __future__ import annotations

import json
from functools import partial
from typing import Any

from ..models import SourceRecord
from ..parsers import BadRow, CsvFormat, Kind, ParsedFile, Parser, SourceFile, csv_rows, iso_time, paise, rows_to_lines

LEDGER = CsvFormat(
    kind=Kind.LEDGER, format_id="sample-ledger", version="1",
    columns=("txn_id", "utr", "customer_id", "amount", "status", "posted_at", "rail"), rrn=None, at="posted_at",
    status="status", statuses={"debit": "debited", "dr": "debited", "reversal": "reversed", "rev": "reversed"})

GATEWAY = CsvFormat(
    kind=Kind.GATEWAY, format_id="sample-gateway", version="1",
    columns=("utr", "rrn", "amount", "status", "updated_at"), at="updated_at",
    status="status", statuses={"success": "success", "captured": "success", "failed": "failed", "failure": "failed",
                               "pending": "pending", "deemed": "pending"})

SETTLEMENT = CsvFormat(
    kind=Kind.SETTLEMENT, format_id="sample-settlement", version="1",
    columns=("utr", "rrn", "amount", "credit_status", "settlement_date"), at="settlement_date",
    status="credit_status", statuses={"c": "credited", "credited": "credited", "y": "credited", "r": "not_credited",
                                      "returned": "not_credited", "n": "not_credited"})

SWITCH_SUCCESS = {"00"}
SWITCH_PENDING = {"RB", "BT", "91", "U68"}  # timeouts and deemed-approved responses: outcome not final


class SwitchLog:
    """One JSON object per line. Any response code that isn't a success or a timeout is a decline."""

    kind = Kind.SWITCH
    format_id = "sample-switch"
    version = "1"
    fields = frozenset({"utr", "amount", "resp_code", "ts"})

    def detect(self, file: SourceFile) -> float:
        first = next((t for _, t in file.lines() if t.strip()), "")
        try:
            row = json.loads(first)
        except ValueError:
            return 0.0
        return 1.0 if isinstance(row, dict) and self.fields <= set(row) else 0.0

    def parse(self, file: SourceFile) -> ParsedFile:
        return rows_to_lines(file, self.kind, [(n, t, partial(self._line, file, t, n)) for n, t in file.lines()
                                               if t.strip()])

    def _line(self, file: SourceFile, text: str, line: int) -> SourceRecord:
        try:
            r: dict[str, Any] = json.loads(text)
        except ValueError as exc:
            raise BadRow("not valid JSON") from exc
        if not isinstance(r, dict):
            raise BadRow("not a JSON object")
        code = str(r["resp_code"]).strip().upper()
        if not code:
            raise BadRow("no response code")
        status = "success" if code in SWITCH_SUCCESS else "pending" if code in SWITCH_PENDING else "failed"
        return SourceRecord(source=self.kind.value, utr=str(r.get("utr") or ""), rrn=str(r.get("rrn") or ""),
                            amount_paise=paise(str(r["amount"])), status=status, at=iso_time(str(r.get("ts") or "")),
                            file=file.name, line=line, file_sha256=file.sha256, raw={k: str(v) for k, v in r.items()})


class BankStatement:
    """A statement of the institution's own bank account: a debit or a credit column is filled, never both."""

    kind = Kind.BANK_STATEMENT
    format_id = "sample-bank-statement"
    version = "1"
    _csv = CsvFormat(kind=Kind.BANK_STATEMENT, format_id="", version="", status="", statuses={},
                     columns=("value_date", "description", "utr", "debit", "credit", "balance"))

    def detect(self, file: SourceFile) -> float:
        return self._csv.detect(file)

    def explain(self, file: SourceFile) -> str:
        return self._csv.explain(file)

    def parse(self, file: SourceFile) -> ParsedFile:
        return csv_rows(file, self.kind, partial(self._line, file))

    def _line(self, file: SourceFile, r: dict[str, str], line: int) -> SourceRecord | None:
        if not r["debit"] and not r["credit"]:
            return None  # opening and closing balance
        if r["debit"] and r["credit"]:
            raise BadRow("both a debit and a credit")
        return SourceRecord(source=self.kind.value, utr=r["utr"], amount_paise=paise(r["debit"] or r["credit"]),
                            status="debited" if r["debit"] else "credited", at=iso_time(r["value_date"]),
                            file=file.name, line=line, file_sha256=file.sha256, raw=r)


SAMPLES: list[Parser] = [LEDGER, GATEWAY, SwitchLog(), SETTLEMENT, BankStatement()]

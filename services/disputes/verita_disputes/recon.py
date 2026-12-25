"""Reconciliation: establish what really happened to a payment from four independent systems.

Sources, each normalised to a small status vocabulary:
- ledger      the institution's own books: debited | reversed
- gateway     the payment gateway / PSP report: success | failed | pending
- switch      the network response log (e.g. NPCI): success | failed | pending
- settlement  the settlement file, the final word on whether the beneficiary got the money:
              credited | not_credited (for ATM: cash dispensed or not)

Records are matched by UTR, falling back to RRN. Every rule that decides the outcome has an id
(RC-x) and lists the exact file lines it relied on, so the decision can be shown to an auditor.
Decisions are deterministic; no model is involved.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .models import Finding, Outcome, Reconciliation, SourceRecord

SWITCH_CODES = {"00": "success"}  # anything else is a decline, unless listed as deemed/pending
SWITCH_PENDING = {"RB", "BT", "91", "U68"}  # timeouts and deemed-approved responses: outcome not final


def _paise(value: str) -> int:
    try:
        return int((Decimal(value.strip()) * 100).to_integral_value())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"bad amount: {value!r}") from exc


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Sources:
    """All loaded source lines, indexed by reference."""

    def __init__(self) -> None:
        self.records: list[SourceRecord] = []
        self.files: dict[str, str] = {}  # file name -> sha256

    # ---- loaders --------------------------------------------------------------------
    def _rows(self, name: str, data: bytes) -> Iterable[tuple[int, dict[str, str]]]:
        self.files[name] = _sha(data)
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
        for i, row in enumerate(reader, start=2):  # line 1 is the header
            yield i, {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}

    def load_ledger(self, name: str, data: bytes) -> int:
        n = 0
        for line, r in self._rows(name, data):
            status = {"debit": "debited", "dr": "debited", "reversal": "reversed", "rev": "reversed"}.get(
                r["status"].lower())
            if status is None:
                raise ValueError(f"{name}:{line}: unknown ledger status {r['status']!r}")
            self.records.append(SourceRecord(source="ledger", utr=r["utr"], rrn=r.get("rrn", ""),
                                             amount_paise=_paise(r["amount"]), status=status, at=r.get("posted_at", ""),
                                             file=name, line=line, file_sha256=self.files[name], raw=r))
            n += 1
        return n

    def load_gateway(self, name: str, data: bytes) -> int:
        n = 0
        for line, r in self._rows(name, data):
            status = {"success": "success", "captured": "success", "failed": "failed", "failure": "failed",
                      "pending": "pending", "deemed": "pending"}.get(r["status"].lower())
            if status is None:
                raise ValueError(f"{name}:{line}: unknown gateway status {r['status']!r}")
            self.records.append(SourceRecord(source="gateway", utr=r["utr"], rrn=r.get("rrn", ""),
                                             amount_paise=_paise(r["amount"]), status=status,
                                             at=r.get("updated_at", ""), file=name, line=line,
                                             file_sha256=self.files[name], raw=r))
            n += 1
        return n

    def load_switch(self, name: str, data: bytes) -> int:
        self.files[name] = _sha(data)
        n = 0
        for line, text in enumerate(data.decode("utf-8").splitlines(), start=1):
            if not text.strip():
                continue
            r = json.loads(text)
            code = str(r["resp_code"]).upper()
            status = SWITCH_CODES.get(code) or ("pending" if code in SWITCH_PENDING else "failed")
            self.records.append(SourceRecord(source="switch", utr=str(r.get("utr", "")), rrn=str(r.get("rrn", "")),
                                             amount_paise=_paise(str(r["amount"])), status=status,
                                             at=str(r.get("ts", "")), file=name, line=line,
                                             file_sha256=self.files[name], raw={k: str(v) for k, v in r.items()}))
            n += 1
        return n

    def load_settlement(self, name: str, data: bytes) -> int:
        n = 0
        for line, r in self._rows(name, data):
            status = {"c": "credited", "credited": "credited", "y": "credited", "r": "not_credited",
                      "returned": "not_credited", "n": "not_credited"}.get(r["credit_status"].lower())
            if status is None:
                raise ValueError(f"{name}:{line}: unknown settlement status {r['credit_status']!r}")
            self.records.append(SourceRecord(source="settlement", utr=r["utr"], rrn=r.get("rrn", ""),
                                             amount_paise=_paise(r["amount"]), status=status,
                                             at=r.get("settlement_date", ""), file=name, line=line,
                                             file_sha256=self.files[name], raw=r))
            n += 1
        return n

    def load_dir(self, folder: str | Path) -> None:
        """Convenience for files named ledger*.csv, gateway*.csv, switch*.jsonl, settlement*.csv."""
        for p in sorted(Path(folder).iterdir()):
            loader = {"ledger": self.load_ledger, "gateway": self.load_gateway, "switch": self.load_switch,
                      "settlement": self.load_settlement}.get(p.name.split("_")[0].split(".")[0])
            if loader:
                loader(p.name, p.read_bytes())

    # ---- lookup ---------------------------------------------------------------------
    def for_reference(self, utr: str, rrn: str = "") -> list[SourceRecord]:
        u, r = utr.strip().upper(), rrn.strip().upper()
        return [x for x in self.records
                if (u and x.utr.upper() == u) or (r and x.rrn and x.rrn.upper() == r)]


def _ref(r: SourceRecord) -> str:
    return f"{r.source}:{r.file}#{r.line}"


def reconcile(records: list[SourceRecord]) -> Reconciliation:
    by: dict[str, list[SourceRecord]] = {}
    for r in records:
        by.setdefault(r.source, []).append(r)
    latest = {s: rs[-1] for s, rs in by.items()}
    ledger = by.get("ledger", [])
    statuses = {s: (latest[s].status if s in latest else "missing")
                for s in ("ledger", "gateway", "switch", "settlement")}
    if any(r.status == "reversed" for r in ledger):
        statuses["ledger"] = "reversed"
    debit = next((r for r in ledger if r.status == "debited"), None)
    seen = sum(1 for s in statuses.values() if s != "missing")

    def result(outcome: Outcome, rule: str, text: str, support: list[SourceRecord],
               extra: list[Finding] | None = None, mismatch: bool = False) -> Reconciliation:
        findings = [Finding(rule=rule, text=text, evidence=[_ref(r) for r in support]), *(extra or [])]
        return Reconciliation(outcome=outcome, rule=rule, findings=findings, statuses=statuses, sources_seen=seen,
                              sources_agree=len({r.source for r in support}),
                              amount_paise=debit.amount_paise if debit else None, amount_mismatch=mismatch,
                              records=records)

    if debit is None:
        return result(Outcome.NOT_FOUND, "RC-0", "No debit for this reference in the ledger.", [])
    reversal = next((r for r in ledger if r.status == "reversed"), None)
    if reversal is not None:
        return result(Outcome.ALREADY_REVERSED, "RC-1", "The ledger already shows a reversal for this payment.",
                      [debit, reversal])

    amounts = {r.source: r.amount_paise for r in latest.values()}
    if len(set(amounts.values())) > 1:
        detail = ", ".join(f"{s} {a / 100:,.2f}" for s, a in sorted(amounts.items()))
        return result(Outcome.CONFLICT, "RC-2", f"Sources disagree on the amount ({detail}).",
                      list(latest.values()), mismatch=True)

    gw, sw, st = latest.get("gateway"), latest.get("switch"), latest.get("settlement")
    responses = [r for r in (gw, sw) if r is not None]
    if st is not None and st.status == "credited":
        failed = [r for r in responses if r.status == "failed"]
        if failed:
            return result(Outcome.CONFLICT, "RC-4",
                          "Settlement shows the beneficiary was credited, but the "
                          + " and ".join(r.source for r in failed) + " reported a failure.", [st, *failed])
        return result(Outcome.CREDITED, "RC-3", "Settlement confirms the beneficiary was credited.",
                      [debit, st, *[r for r in responses if r.status == "success"]])
    if st is not None and st.status == "not_credited":
        succeeded = [r for r in responses if r.status == "success"]
        if gw is not None and gw.status == "success" and (sw is None or sw.status == "success"):
            return result(Outcome.CONFLICT, "RC-6",
                          "Settlement shows no credit, but the gateway reported success.", [st, *succeeded])
        return result(Outcome.NOT_CREDITED, "RC-5", "Settlement shows the beneficiary was not credited.",
                      [debit, st, *[r for r in responses if r.status in {"failed", "pending"}]])
    # no settlement line yet
    if responses and all(r.status == "failed" for r in responses):
        return result(Outcome.NOT_CREDITED, "RC-7",
                      "No settlement line, and every response for this payment was a failure.", [debit, *responses])
    if any(r.status == "success" for r in responses):
        return result(Outcome.PENDING, "RC-9", "A success response exists but settlement hasn't confirmed it yet.",
                      [r for r in responses if r.status == "success"])
    return result(Outcome.PENDING, "RC-8", "The outcome isn't final yet (timeout or deemed response, no settlement).",
                  [debit, *responses])

"""Reconciliation: establish what really happened to a payment from four independent systems.

Files are read by the parsers in `parsers.py`, each into a small status vocabulary:
- ledger      the institution's own books: debited | reversed
- gateway     the payment gateway / PSP report: success | failed | pending
- switch      the network response log (e.g. NPCI): success | failed | pending
- settlement  the settlement file, the final word on whether the beneficiary got the money:
              credited | not_credited (for ATM: cash dispensed or not) | returned (not credited, and the money
              went back to the payer's bank on the line's date: R in para 4.6 of the Directions)
- bank_statement  the institution's account at its bank: debited | credited. Shown as evidence; it can raise a
              disagreement about the amount but never decides the outcome. At the payer's bank, a credit for the
              payment shows that the money came back

Records are matched by UTR, falling back to RRN. Every rule that decides the outcome has an id
(RC-x) and lists the exact file lines it relied on, so the decision can be shown to an auditor.
Decisions are deterministic; no model is involved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .formats import default_registry
from .models import Finding, Outcome, QuarantinedRow, Reconciliation, SourceRecord
from .parsers import REFUND_STATUSES, FileRejected, Kind, ParserRegistry, SourceFile, label


@dataclass
class LoadReport:
    file: str
    sha256: str
    parser: str  # format id/version
    loaded: int = 0
    duplicates: int = 0  # lines another file (or an earlier line) already had
    skipped: int = 0
    quarantined: list[QuarantinedRow] = field(default_factory=list)
    already_loaded: bool = False  # the same bytes were loaded before, under any name: nothing changed


class Sources:
    """All loaded source lines, indexed by reference."""

    def __init__(self, registry: ParserRegistry | None = None) -> None:
        self.registry = registry or default_registry()
        self.records: list[SourceRecord] = []
        self.quarantined: list[QuarantinedRow] = []
        self.files: dict[str, str] = {}  # file name -> sha256
        self._reports: dict[str, LoadReport] = {}  # sha256 -> what loading it did
        self._lines: dict[tuple[object, ...], SourceRecord] = {}

    # ---- loading --------------------------------------------------------------------
    def load(self, name: str, data: bytes, *, kind: Kind | None = None, format_id: str | None = None,
             version: str | None = None) -> LoadReport:
        """Load one file. All of it or none: a rejected file (`FileRejected`) leaves nothing behind. Loading the same
        bytes again changes nothing."""
        file = SourceFile(name, data)
        if (before := self._reports.get(file.sha256)) is not None:
            return LoadReport(before.file, file.sha256, before.parser, already_loaded=True)
        if name in self.files:  # a corrected file under the old name: "file#line" must still mean one line
            file = SourceFile(f"{name}@{file.sha256[:8]}", data)
        parser, parsed = self.registry.parse(file, kind=kind, format_id=format_id, version=version)
        report = LoadReport(file.name, file.sha256, label(parser), skipped=parsed.skipped,
                            quarantined=parsed.quarantined)
        for record in parsed.records:
            key = (record.source, tuple(sorted((k, str(v)) for k, v in record.raw.items())))
            if (first := self._lines.get(key)) is not None:
                first.also_in.append(f"{record.file}#{record.line}")
                report.duplicates += 1
                continue
            self._lines[key] = record
            self.records.append(record)
            report.loaded += 1
        self.quarantined += parsed.quarantined
        self.files[file.name] = file.sha256
        self._reports[file.sha256] = report
        return report

    def load_dir(self, folder: str | Path) -> tuple[list[LoadReport], list[FileRejected]]:
        """Load every file in a folder, in name order. Rejected files are returned, not skipped silently."""
        loaded, rejected = [], []
        for p in sorted(Path(folder).iterdir()):
            if p.is_file() and not p.name.startswith("."):
                try:
                    loaded.append(self.load(p.name, p.read_bytes()))
                except FileRejected as exc:
                    rejected.append(exc)
        return loaded, rejected

    # ---- lookup ---------------------------------------------------------------------
    def for_reference(self, utr: str, rrn: str = "") -> list[SourceRecord]:
        """Lines that carry either reference, in either column: for UPI the UTR and the RRN are the same number, and a
        card case may be opened with the RRN or the ARN."""
        refs = {utr.strip().upper(), rrn.strip().upper()} - {""}
        return [x for x in self.records if x.utr.upper() in refs or x.rrn.upper() in refs]

    def aliases(self, ref: str) -> list[str]:
        """The payment's other reference, if the files tie one to it and to nothing else. Test systems and careless
        exports reuse numbers, and a shared number must never join two payments."""
        ref = ref.strip().upper()
        if not ref:
            return []
        near = {x for r in self.for_reference(ref) for x in (r.utr.upper(), r.rrn.upper())} - {ref, ""}
        return sorted(a for a in near if {x for r in self.for_reference(a) for x in (r.utr.upper(), r.rrn.upper())}
                      <= {a, ref, ""})

    def quarantined_for(self, records: list[SourceRecord], utr: str, rrn: str = "") -> list[QuarantinedRow]:
        """Unreadable rows that mention this payment anywhere in their text, by any reference it is known by."""
        refs = {x.strip().upper() for x in (utr, rrn, *(r.utr for r in records), *(r.rrn for r in records))} - {""}
        return [q for q in self.quarantined
                if refs & {t.upper() for t in re.findall(r"[A-Za-z0-9_-]+", q.raw)}]

    def reconcile(self, utr: str, rrn: str = "") -> Reconciliation:
        records = self.for_reference(utr, rrn)
        return reconcile(records, self.quarantined_for(records, utr, rrn))


def _ref(r: SourceRecord) -> str:
    return f"{r.source}:{r.file}#{r.line}"


_FINAL = {"pending": 0, "failed": 1, "success": 2}  # one payment only moves this way: a failure can still be captured
_REFUND_FINAL = {"refund_pending": 0, "refunded": 1, "refund_failed": 2}


def _payment_lines(records: list[SourceRecord]) -> list[SourceRecord]:
    """Without the refunds. Where a provider names its payment, an old status that arrives late can't replace the one
    the payment ended in."""
    best: dict[str, SourceRecord] = {}
    for r in records:
        if r.source == "gateway" and (pid := r.raw.get("payment_id")) and r.status in _FINAL:
            if pid not in best or _FINAL[r.status] >= _FINAL[best[pid].status]:
                best[pid] = r
    return [r for r in records if r.status not in REFUND_STATUSES
            and (r.source != "gateway" or not r.raw.get("payment_id") or best.get(r.raw["payment_id"]) is r)]


def _refund_lines(records: list[SourceRecord]) -> list[SourceRecord]:
    """One line per refund, in the state it ended in, whichever sources and snapshots mention it."""
    best: dict[str, SourceRecord] = {}
    for r in records:
        if r.status in REFUND_STATUSES:
            rid = str(r.raw["refund_id"])
            if rid not in best or _REFUND_FINAL[r.status] > _REFUND_FINAL[best[rid].status]:
                best[rid] = r
    return list(best.values())


def return_lines(records: list[SourceRecord], *, payers_bank: bool) -> list[SourceRecord]:
    """The lines that show the money of an uncredited payment going back to the payer's bank. A credit on our own bank
    statement only means that if we are the payer's bank."""
    return [r for r in records if (r.source == "settlement" and r.status == "returned")
            or (payers_bank and r.source == "bank_statement" and r.status == "credited")]


def reconcile(records: list[SourceRecord], quarantined: list[QuarantinedRow] | None = None) -> Reconciliation:
    unreadable = quarantined or []
    by: dict[str, list[SourceRecord]] = {}
    for r in _payment_lines(records):
        by.setdefault(r.source, []).append(r)
    refunds = _refund_lines(records)
    latest = {s: rs[-1] for s, rs in by.items()}
    ledger = by.get("ledger", [])
    statement = by.get("bank_statement", [])
    statuses = {s: (latest[s].status if s in latest else "missing")
                for s in ("ledger", "gateway", "switch", "settlement")}
    if any(r.status == "reversed" for r in ledger):
        statuses["ledger"] = "reversed"
    if statement:
        statuses["bank_statement"] = statement[-1].status
    debit = next((r for r in ledger if r.status == "debited"), None)
    seen = sum(1 for s in statuses.values() if s != "missing")

    def result(outcome: Outcome, rule: str, text: str, support: list[SourceRecord],
               extra: list[Finding] | None = None, mismatch: bool = False) -> Reconciliation:
        findings = [Finding(rule=rule, text=text, evidence=[_ref(r) for r in support]), *(extra or [])]
        return Reconciliation(outcome=outcome, rule=rule, findings=findings, statuses=statuses, sources_seen=seen,
                              sources_agree=len({r.source for r in support}),
                              amount_paise=debit.amount_paise if debit else None, amount_mismatch=mismatch,
                              records=records, quarantined=unreadable)

    if unreadable and not any(r.status == "reversed" for r in ledger):
        # The missing row could be the credit or the reversal, so nothing may run on the others alone.
        unclear = result(Outcome.CONFLICT, "RC-10", "A row about this payment couldn't be read, so the sources are "
                   "incomplete until someone checks it.", [])
        unclear.findings[0].evidence = [f"{q.source}:{q.file}#{q.line}" for q in unreadable]
        return unclear
    if debit is None:
        return result(Outcome.NOT_FOUND, "RC-0", "No debit for this reference in the ledger.", [])
    reversal = next((r for r in ledger if r.status == "reversed"), None)
    if reversal is not None:
        return result(Outcome.ALREADY_REVERSED, "RC-1", "The ledger already shows a reversal for this payment.",
                      [debit, reversal])

    pending = [r for r in refunds if r.status == "refund_pending"]
    refunded = [r for r in refunds if r.status == "refunded"]
    if pending:
        return result(Outcome.PENDING, "RC-12", "The provider is still processing a refund of this payment.",
                      [debit, *pending, *refunded])
    if refunded:
        back = sum(r.amount_paise for r in refunded)
        if back >= debit.amount_paise:
            return result(Outcome.ALREADY_REVERSED, "RC-11", "The provider has refunded this payment in full.",
                          [debit, *refunded])
        return result(Outcome.CONFLICT, "RC-13", f"The provider has refunded only Rs {back / 100:,.2f} of this "
                      "payment, so a person must decide about the rest.", [debit, *refunded])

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
    if st is not None and st.status in {"not_credited", "returned"}:
        succeeded = [r for r in responses if r.status == "success"]
        if gw is not None and gw.status == "success" and (sw is None or sw.status == "success"):
            return result(Outcome.CONFLICT, "RC-6",
                          "Settlement shows no credit, but the gateway reported success.", [st, *succeeded])
        return result(Outcome.NOT_CREDITED, "RC-5", "Settlement shows the beneficiary was not credited"
                      + (" and the money was returned." if st.status == "returned" else "."),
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

"""File parsers: turn one bank's or provider's file into the lines reconciliation reads.

A parser says which system the file comes from (`kind`), which layout it reads (`format_id`, `version`), how sure it is
that a file has that layout (`detect`), and how to read it (`parse`). The registry picks the parser. It never guesses:

- no parser recognises the file, or two do about equally well -> the file is rejected with the reason
- the layout is known but in another version -> rejected
- a row that can't be read -> that row is quarantined with the reason, and the rest of the file still loads

Every line keeps its file name, line number and the file's SHA-256. docs/parsers.md shows how to add a layout.
"""

from __future__ import annotations

import csv
import hashlib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from functools import cached_property, partial
from typing import Protocol

from .models import QuarantinedRow, SourceRecord


class Kind(StrEnum):
    LEDGER = "ledger"  # the institution's own books
    GATEWAY = "gateway"  # the payment gateway's or PSP's report
    SWITCH = "switch"  # the network's response log
    SETTLEMENT = "settlement"  # who was credited in the end
    BANK_STATEMENT = "bank_statement"  # the institution's account at its bank


# Lines about money going back. They need raw["refund_id"], and are never taken for the status of the payment itself.
REFUND_STATUSES = frozenset({"refund_pending", "refunded", "refund_failed"})

# What a line of each kind may say. Reconciliation knows only these words.
STATUSES: dict[Kind, frozenset[str]] = {
    Kind.LEDGER: frozenset({"debited", "reversed"}),
    Kind.GATEWAY: frozenset({"success", "failed", "pending", *REFUND_STATUSES}),
    Kind.SWITCH: frozenset({"success", "failed", "pending"}),
    Kind.SETTLEMENT: frozenset({"credited", "not_credited", "returned", "refunded"}),
    Kind.BANK_STATEMENT: frozenset({"debited", "credited"}),
}

SURE = 0.8  # below this a parser doesn't recognise the file
CLEAR_LEAD = 0.1  # the best parser must be this much surer than the next one
VERSION_MARK = re.compile(r"^#\s*verita-format:\s*(?P<id>[a-z0-9_-]+)/(?P<version>[A-Za-z0-9._-]+)\s*$")


class FileRejected(ValueError):
    """The whole file was refused; nothing was loaded from it."""


class UnknownFormat(FileRejected):
    pass


class AmbiguousFormat(FileRejected):
    pass


class VersionMismatch(FileRejected):
    pass


class BadRow(ValueError):
    """Raised while reading one row; the message becomes the quarantine reason."""


@dataclass(frozen=True)
class SourceFile:
    name: str
    data: bytes

    @cached_property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @cached_property
    def text(self) -> str:
        try:
            return self.data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise FileRejected(f"{self.name}: not a UTF-8 text file") from exc

    @cached_property
    def declared(self) -> tuple[str, str] | None:
        """(format id, version) from an optional first line: `# verita-format: my-bank-ledger/2`."""
        m = VERSION_MARK.match(self.text.split("\n", 1)[0].rstrip("\r"))
        return (m["id"], m["version"]) if m else None

    def lines(self) -> Iterator[tuple[int, str]]:
        """(line number, text) without the marker line. Numbers are those of the real file."""
        for n, line in enumerate(self.text.replace("\r\n", "\n").split("\n"), start=1):
            if not (n == 1 and self.declared):
                yield n, line


@dataclass
class ParsedFile:
    records: list[SourceRecord] = field(default_factory=list)
    quarantined: list[QuarantinedRow] = field(default_factory=list)
    skipped: int = 0  # rows this format has that say nothing about a payment (totals, fees)


class Parser(Protocol):
    @property
    def kind(self) -> Kind: ...

    @property
    def format_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def detect(self, file: SourceFile) -> float:
        """How sure this parser is that it can read the file, 0 to 1. Look at the layout, not the file name."""

    def parse(self, file: SourceFile) -> ParsedFile: ...

    # Optional: `explain(file) -> str`, why it isn't sure, for the message a person gets.


def label(p: Parser) -> str:
    return f"{p.format_id}/{p.version}"


class ParserRegistry:
    def __init__(self, parsers: Iterable[Parser] = ()) -> None:
        self._parsers: dict[tuple[str, str], Parser] = {}
        for p in parsers:
            self.register(p)

    def register(self, parser: Parser) -> None:
        key = (parser.format_id, parser.version)
        if key in self._parsers:
            raise ValueError(f"parser {label(parser)} is already registered")
        Kind(parser.kind)
        self._parsers[key] = parser

    def all(self) -> list[Parser]:
        return sorted(self._parsers.values(), key=lambda p: (p.kind, p.format_id, p.version))

    def pick(self, file: SourceFile, *, kind: Kind | None = None, format_id: str | None = None,
             version: str | None = None) -> Parser:
        """The one parser for this file. `kind`, `format_id` and `version` are what the sender says it is: they can
        rule a parser out, but never make one read a file it doesn't recognise."""
        if format_id is None and file.declared:
            format_id, version = file.declared
        candidates = [p for p in self.all() if kind is None or p.kind == kind]
        if format_id is not None:
            named = [p for p in candidates if p.format_id == format_id]
            if not named:
                raise UnknownFormat(f"{file.name}: no parser for format {format_id!r}"
                                    + (f" as a {kind.value} file" if kind else ""))
            candidates = [p for p in named if version is None or p.version == version]
            if not candidates:
                have = ", ".join(p.version for p in named)
                raise VersionMismatch(f"{file.name}: this is {format_id} version {version}, and only version {have} "
                                      "can be read")
        if not file.text.strip():
            raise UnknownFormat(f"{file.name}: the file is empty")
        scored = sorted(((p.detect(file), p) for p in candidates), key=lambda x: -x[0])
        sure = [(c, p) for c, p in scored if c >= SURE]
        if not sure:
            raise UnknownFormat(f"{file.name}: no parser recognises this layout" + self._closest(file, scored))
        rivals = [p for c, p in sure if sure[0][0] - c < CLEAR_LEAD]
        if len(rivals) > 1:
            raise AmbiguousFormat(f"{file.name}: could be {' or '.join(label(p) for p in rivals)}; say which one")
        return rivals[0]

    @staticmethod
    def _closest(file: SourceFile, scored: list[tuple[float, Parser]]) -> str:
        if not scored or scored[0][0] <= 0:
            return ""
        best = scored[0][1]
        explain = getattr(best, "explain", None)
        why = explain(file) if explain else ""
        return f"; the closest is {label(best)}" + (f" ({why})" if why else "")

    def parse(self, file: SourceFile, *, kind: Kind | None = None, format_id: str | None = None,
              version: str | None = None) -> tuple[Parser, ParsedFile]:
        parser = self.pick(file, kind=kind, format_id=format_id, version=version)
        try:
            parsed = parser.parse(file)
        except FileRejected:
            raise
        except Exception as exc:
            raise FileRejected(f"{file.name}: {label(parser)} could not read the file "
                               f"({type(exc).__name__}: {exc})") from exc
        for r in parsed.records:  # a parser that invents a word would silently change what reconciliation concludes
            if r.source != parser.kind or r.status not in STATUSES[Kind(parser.kind)]:
                raise FileRejected(f"{file.name}: {label(parser)} returned {r.source}/{r.status} on line {r.line}, "
                                   "which isn't allowed for its kind")
            if r.status in REFUND_STATUSES and not r.raw.get("refund_id"):
                raise FileRejected(f"{file.name}: {label(parser)} returned a refund without its id on line {r.line}")
        return parser, parsed


_RUPEES = re.compile(r"[0-9]{1,13}(\.[0-9]{1,2}0*)?")


# ---- helpers for writing parsers -------------------------------------------------------------------
def paise(value: str) -> int:
    """'1500.00' -> 150000. Refuses signs, zero, separators, exponents and fractions of a paisa; never rounds."""
    text = value.strip()
    if not _RUPEES.fullmatch(text):
        raise BadRow(f"bad amount: {value!r}")
    amount = int(Decimal(text) * 100)
    if amount == 0:
        raise BadRow(f"amount must be more than zero: {value!r}")
    return amount


def iso_time(value: str) -> str:
    if value:
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise BadRow(f"bad date: {value!r}") from exc
    return value


def rows_to_lines(file: SourceFile, kind: Kind, rows: Iterable[tuple[int, str, Callable[[], SourceRecord | None]]]
                  ) -> ParsedFile:
    """Run one reader per row. `None` means the row says nothing about a payment; BadRow, a missing column or a value
    of the wrong type quarantines it."""
    out = ParsedFile()
    for line, raw, read in rows:
        try:
            record = read()
            if record is None:
                out.skipped += 1
                continue
            if not record.utr and not record.rrn:
                raise BadRow("no payment reference (UTR or RRN)")
            out.records.append(record)
        except (BadRow, KeyError, TypeError, ValueError) as exc:
            reason = f"missing {exc}" if isinstance(exc, KeyError) else str(exc)
            out.quarantined.append(QuarantinedRow(source=kind.value, file=file.name, line=line,
                                                  file_sha256=file.sha256, reason=reason, raw=raw))
    return out


def csv_cells(text: str, delimiter: str = ",") -> list[str]:
    """One line of a CSV. Each line is read on its own: a stray quote then spoils its own row, not all that follow."""
    try:
        return [c.strip() for c in next(csv.reader([text], delimiter=delimiter, strict=True), [])]
    except csv.Error as exc:
        raise BadRow(f"broken quoting: {exc}") from exc


def csv_header(file: SourceFile, delimiter: str = ",") -> list[str]:
    first = next((text for _, text in file.lines() if text.strip()), "")
    try:
        return [c.lower() for c in csv_cells(first, delimiter)]
    except BadRow:
        return []


def csv_rows(file: SourceFile, kind: Kind, read: Callable[[dict[str, str], int], SourceRecord | None],
             delimiter: str = ",") -> ParsedFile:
    """Call `read(row, line)` for each row under the header, with the column names in lower case."""
    header = csv_header(file, delimiter)
    if len(set(header)) != len(header):
        raise FileRejected(f"{file.name}: a column name appears twice")

    def one(text: str, line: int) -> SourceRecord | None:
        cells = csv_cells(text, delimiter)
        if len(cells) != len(header):
            raise BadRow(f"{len(cells)} cells in a row, the header has {len(header)}")
        return read(dict(zip(header, cells, strict=True)), line)

    body = [(n, t) for n, t in file.lines() if t.strip()][1:]
    return rows_to_lines(file, kind, [(n, t, partial(one, t, n)) for n, t in body])


@dataclass(frozen=True)
class CsvFormat:
    """A CSV layout described as data. Enough for most bank reports; write a class with the same four members for
    anything else."""

    kind: Kind
    format_id: str
    version: str
    columns: tuple[str, ...]  # every column the layout has, in lower case
    statuses: Mapping[str, str]  # the file's word, in lower case -> the kind's word (STATUSES)
    status: str  # which column holds the status
    amount: str = "amount"
    utr: str = "utr"
    rrn: str | None = "rrn"
    at: str | None = None
    delimiter: str = ","
    read_amount: Callable[[str], int] = paise
    read_time: Callable[[str], str] = iso_time

    def detect(self, file: SourceFile) -> float:
        header, want = set(csv_header(file, self.delimiter)), set(self.columns)
        if want <= header:
            return 1.0 if header == want else 0.85  # extra columns: probably this one, unless another fits exactly
        return 0.7 * len(want & header) / len(want | header)

    def explain(self, file: SourceFile) -> str:
        missing = [c for c in self.columns if c not in csv_header(file, self.delimiter)]
        return f"missing column{'s' if len(missing) > 1 else ''} {', '.join(missing)}" if missing else ""

    def parse(self, file: SourceFile) -> ParsedFile:
        return csv_rows(file, self.kind, partial(self._line, file), self.delimiter)

    def _line(self, file: SourceFile, r: dict[str, str], line: int) -> SourceRecord:
        said = r[self.status]
        status = self.statuses.get(said.lower())
        if status is None:
            raise BadRow(f"unknown {self.kind.value} status {said!r}")
        return SourceRecord(source=self.kind.value, utr=r[self.utr], rrn=r.get(self.rrn, "") if self.rrn else "",
                            amount_paise=self.read_amount(r[self.amount]), status=status,
                            at=self.read_time(r[self.at]) if self.at else "", file=file.name, line=line,
                            file_sha256=file.sha256, raw=r)

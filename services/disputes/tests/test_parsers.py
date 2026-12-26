"""File parsers: detection, rejection, quarantine, duplicates and loading the same file twice."""

from __future__ import annotations

import re
import sys
import types
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sandbox import ROOT, TENANT
from verita_disputes import (
    Action,
    AmbiguousFormat,
    CaseStatus,
    Complaint,
    FileRejected,
    Kind,
    Outcome,
    ParserRegistry,
    Rail,
    Sources,
    UnknownFormat,
    VersionMismatch,
)
from verita_disputes.cli import main as cli
from verita_disputes.evidence import build_pack, pack_pdf
from verita_disputes.formats import default_registry
from verita_disputes.formats.samples import LEDGER, SETTLEMENT
from verita_disputes.parsers import BadRow, SourceFile, paise

LEDGER_HEAD = "txn_id,utr,customer_id,amount,status,posted_at,rail"
SETTLE_HEAD = "utr,rrn,amount,credit_status,settlement_date"
FILES = {
    Kind.LEDGER: f"{LEDGER_HEAD}\nT1,U1,c,100.00,DEBIT,2026-12-24,upi_p2p",
    Kind.GATEWAY: "utr,rrn,amount,status,updated_at\nU1,,100.00,FAILED,",
    Kind.SWITCH: '{"utr": "U1", "amount": "100.00", "resp_code": "U30", "ts": "2026-12-24T10:00:00+05:30"}',
    Kind.SETTLEMENT: f"{SETTLE_HEAD}\nU1,,100.00,R,2026-12-25",
    Kind.BANK_STATEMENT: "value_date,description,utr,debit,credit,balance\n2026-12-24,Opening,,,,500.00\n"
                         "2026-12-24,UPI,U1,100.00,,400.00",
}


def loaded(*files: str) -> Sources:
    s = Sources()
    for i, text in enumerate(files):
        s.load(f"f{i}.txt", text.encode())
    return s


# ---- which parser ----------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", list(Kind))
def test_each_layout_is_recognised_whatever_the_file_is_called(kind: Kind) -> None:
    s = Sources()
    report = s.load("upload.bin", FILES[kind].encode())
    assert report.loaded == 1 and not report.quarantined and s.records[0].source == kind.value
    assert s.records[0].file_sha256 == report.sha256 and s.records[0].line == (1 if kind is Kind.SWITCH else
                                                                               3 if kind is Kind.BANK_STATEMENT else 2)


@pytest.mark.parametrize(("data", "why"), [
    (b"a,b,c\n1,2,3", "no parser recognises"),
    (b"", "empty"),
    (b"  \n\n", "empty"),
    (b"\xff\xfe\x00bad", "not a UTF-8"),
    (b"utr,amount,credit_status,settlement_date\nU1,1.00,C,", "closest is sample-settlement/1 (missing column rrn)"),
])
def test_an_unknown_layout_is_rejected_with_the_reason(data: bytes, why: str) -> None:
    s = Sources()
    with pytest.raises(FileRejected, match=re.escape(why)):
        s.load("x.csv", data)
    assert not s.records and not s.files and not s.quarantined


def test_two_parsers_that_both_fit_are_never_chosen_between() -> None:
    twin = replace(SETTLEMENT, format_id="other-bank", statuses={"c": "not_credited"})
    s = Sources(ParserRegistry([SETTLEMENT, twin]))
    data = f"{SETTLE_HEAD}\nU1,,1.00,C,".encode()
    with pytest.raises(AmbiguousFormat, match="other-bank/1 or sample-settlement/1"):
        s.load("x.csv", data)
    assert s.load("x.csv", data, format_id="other-bank").parser == "other-bank/1"


def test_naming_a_format_cannot_make_it_read_another_layout() -> None:
    with pytest.raises(UnknownFormat):
        Sources().load("x.csv", FILES[Kind.LEDGER].encode(), format_id="sample-settlement")
    with pytest.raises(UnknownFormat):
        Sources().load("x.csv", FILES[Kind.LEDGER].encode(), kind=Kind.SETTLEMENT)
    with pytest.raises(UnknownFormat, match="no parser for format 'nope'"):
        Sources().load("x.csv", FILES[Kind.LEDGER].encode(), format_id="nope")


def test_another_version_is_rejected_and_the_marker_keeps_line_numbers() -> None:
    body = FILES[Kind.SETTLEMENT]
    with pytest.raises(VersionMismatch, match="version 2, and only version 1"):
        Sources().load("x.csv", f"# verita-format: sample-settlement/2\n{body}".encode())
    with pytest.raises(VersionMismatch):
        Sources().load("x.csv", body.encode(), format_id="sample-settlement", version="9")
    s = Sources()
    s.load("x.csv", f"# verita-format: sample-settlement/1\n{body}".encode())
    assert s.records[0].line == 3


def test_a_parser_cannot_invent_a_status() -> None:
    odd = replace(SETTLEMENT, statuses={"r": "probably_fine"})
    with pytest.raises(FileRejected, match="isn't allowed for its kind"):
        Sources(ParserRegistry([odd])).load("x.csv", FILES[Kind.SETTLEMENT].encode())


def test_the_same_parser_cannot_be_registered_twice() -> None:
    with pytest.raises(ValueError, match="already registered"):
        ParserRegistry([LEDGER, LEDGER])


# ---- quarantine ------------------------------------------------------------------------------------
@pytest.mark.parametrize(("row", "why"), [
    ("T2,U2,c,1.00,WHAT,,upi", "unknown ledger status 'WHAT'"),
    ("T2,U2,c,abc,DEBIT,,upi", "bad amount"),
    ("T2,U2,c,NaN,DEBIT,,upi", "bad amount"),
    ("T2,U2,c,1.005,DEBIT,,upi", "bad amount"),
    ("T2,U2,c,-5,DEBIT,,upi", "bad amount"),
    ("T2,U2,c,0.00,DEBIT,,upi", "more than zero"),
    ("T2,U2,c,1.00,DEBIT,24/12/26,upi", "bad date"),
    ("T2,U2,c,1.00,DEBIT", "5 cells in a row, the header has 7"),
    ('T2,"1,500",U2,c,1.00,DEBIT,,upi', "8 cells"),
    ("T2,,c,1.00,DEBIT,,upi", "no payment reference"),
    ('"T2,U2,c,1.00,DEBIT,,upi', "broken quoting"),
])
def test_a_bad_row_is_set_aside_and_the_rest_loads(row: str, why: str) -> None:
    s = Sources()
    report = s.load("l.csv", f"{LEDGER_HEAD}\nT1,U1,c,1.00,DEBIT,,upi\n{row}\nT3,U3,c,1.00,DEBIT,,upi".encode())
    assert [(r.utr, r.line) for r in s.records] == [("U1", 2), ("U3", 4)]
    assert len(report.quarantined) == 1 and why in report.quarantined[0].reason and report.quarantined[0].line == 3


@pytest.mark.parametrize("row", ["{broken", "[1]", '{"utr": "U1", "amount": "1.00", "ts": ""}',
                                 '{"utr": "U1", "amount": null, "resp_code": "00"}',
                                 '{"utr": "U1", "amount": "1.00", "resp_code": ""}'])
def test_a_bad_switch_line_is_set_aside(row: str) -> None:
    s = loaded(FILES[Kind.SWITCH] + "\n" + row)
    assert len(s.records) == 1 and len(s.quarantined) == 1


def test_an_unreadable_row_about_a_payment_stops_its_reversal() -> None:
    files = [FILES[Kind.LEDGER], FILES[Kind.GATEWAY], FILES[Kind.SETTLEMENT]]
    assert loaded(*files).reconcile("U1").outcome is Outcome.NOT_CREDITED
    r = loaded(*files, f"{LEDGER_HEAD}\nT9,U1,c,1OO.00,REVERSAL,2026-12-25,upi_p2p").reconcile("u1 ")
    assert (r.outcome, r.rule) == (Outcome.CONFLICT, "RC-10") and r.findings[0].evidence == ["ledger:f3.txt#2"]
    # by the other reference it is known by, too
    gateway = "utr,rrn,amount,status,updated_at\nU1,636000000001,100.00,FAILED,"
    s = loaded(files[0], gateway, files[2], f"{SETTLE_HEAD}\n,636000000001,100.00,?,")
    assert s.reconcile("U1").rule == "RC-10" and s.reconcile("U10").rule == "RC-0"


def test_quarantined_rows_show_on_the_case_and_in_the_evidence_pack(world: Any) -> None:
    svc = world.disputes
    case = svc.submit(svc.intake(Complaint(channel="app", reference="a"), utr="UTR1001", rail=Rail.UPI_P2P).case_id)
    svc.sources.load("late.csv", f"{SETTLE_HEAD}\nUTR1001,,1500.00,<b>?</b>,\nUTR1002,,2000.00,C,2026-12-25".encode())
    after = svc.decide(case.case_id, by="maya@acme", accept=True, reason="settlement shows R")
    assert after.status is CaseStatus.ESCALATED and world.dispute_ops.reversals == {}  # blocked by the fresh check
    case = svc.refresh(case.case_id)
    assert case.recommendation.action is Action.ESCALATE and case.reconciliation.quarantined[0].line == 2
    pack = build_pack(case, world.gateway, world.evidence)
    assert pack["reconciliation"]["unreadable_rows"][0]["file"] == "late.csv" and pack_pdf(pack)[:5] == b"%PDF-"
    assert svc.store.get(TENANT, case.case_id).reconciliation.quarantined


@pytest.mark.parametrize("bad", ["", "1,500", "1e999", "1_000", "١٢", "inf", "0", "-0.01", "0.001"])
def test_amounts_are_never_rounded_or_guessed(bad: str) -> None:
    with pytest.raises(BadRow):
        paise(bad)


# ---- duplicates --------------------------------------------------------------------------------------
def test_the_same_file_twice_changes_nothing() -> None:
    s = Sources()
    data = (FILES[Kind.LEDGER] + "\nT2,U2,c,x,DEBIT,,upi").encode()
    first, again = s.load("a.csv", data), s.load("renamed.csv", data)
    assert again.already_loaded and again.sha256 == first.sha256 and again.file == "a.csv"
    assert len(s.records) == 1 and len(s.quarantined) == 1 and list(s.files) == ["a.csv"]


def test_the_same_line_in_two_files_counts_once_and_names_both() -> None:
    more = f"{LEDGER_HEAD}\nT0,U0,c,5.00,DEBIT,2026-12-23,upi_p2p\nT1,U1,c,100.00,DEBIT,2026-12-24,upi_p2p"
    s = loaded(FILES[Kind.LEDGER], more)
    assert len(s.records) == 2 and s.for_reference("U1")[0].also_in == ["f1.txt#3"]


def test_an_old_line_sent_again_does_not_undo_a_newer_one() -> None:
    credited = f"{SETTLE_HEAD}\nU1,,100.00,C,2026-12-24"
    returned = f"{SETTLE_HEAD}\nU1,,100.00,R,2026-12-25"
    s = loaded(FILES[Kind.LEDGER], credited, returned, credited + "\nU5,,1.00,C,")
    assert s.reconcile("U1").statuses["settlement"] == "not_credited"


def test_a_corrected_file_under_the_same_name_keeps_both_apart() -> None:
    s = Sources()
    s.load("day.csv", FILES[Kind.LEDGER].encode())
    second = s.load("day.csv", (FILES[Kind.LEDGER] + "\nT2,U2,c,1.00,DEBIT,,upi").encode())
    assert second.file.startswith("day.csv@") and s.for_reference("U2")[0].file == second.file
    assert all(s.files[r.file] == r.file_sha256 for r in s.records)


def test_a_folder_reports_what_it_could_not_load(tmp_path: Path) -> None:
    (tmp_path / "a.csv").write_text(FILES[Kind.LEDGER])
    (tmp_path / "b.csv").write_text("who,knows\n1,2")
    reports, rejected = Sources().load_dir(tmp_path)
    assert [r.file for r in reports] == ["a.csv"] and "b.csv" in str(rejected[0])


def test_a_bank_statement_can_only_make_the_result_stricter() -> None:
    base = [FILES[Kind.LEDGER], FILES[Kind.GATEWAY], FILES[Kind.SETTLEMENT]]
    same = loaded(*base, FILES[Kind.BANK_STATEMENT]).reconcile("U1")
    assert same.rule == "RC-5" and same.sources_agree == 3 and same.statuses["bank_statement"] == "debited"
    other = loaded(*base, FILES[Kind.BANK_STATEMENT].replace("100.00", "101.00")).reconcile("U1")
    assert other.rule == "RC-2"


# ---- command line and docs ---------------------------------------------------------------------------
def test_cli_lists_and_checks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(["parsers", "list"]) == 0
    assert "settlement      sample-settlement/1" in capsys.readouterr().out
    good, bad, odd = tmp_path / "g.csv", tmp_path / "b.csv", tmp_path / "o.csv"
    good.write_text(FILES[Kind.SETTLEMENT])
    bad.write_text(FILES[Kind.SETTLEMENT] + "\nU2,,1.00,?,")
    odd.write_text("a,b\n1,2")
    assert cli(["parsers", "check", str(good)]) == 0
    assert "#2: U1 not_credited 100.00" in capsys.readouterr().out
    assert cli(["parsers", "check", str(bad)]) == 1
    assert "#3 quarantined: unknown settlement status '?'" in capsys.readouterr().out
    assert cli(["parsers", "check", str(odd)]) == 1
    assert "REJECTED" in capsys.readouterr().out
    assert cli(["parsers", "check", str(tmp_path / "none.csv")]) == 1


def test_the_other_commands_still_work(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(["check-policy", str(Path(ROOT) / "policies" / "disputes" / "reject_dispute.yaml")]) == 0
    assert "OK" in capsys.readouterr().out


def test_the_worked_example_in_the_docs_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs the parser and the test template exactly as docs/parsers.md prints them."""
    blocks = re.findall(r"```python\n(.*?)```", (Path(ROOT) / "docs" / "parsers.md").read_text(), re.DOTALL)
    module = types.ModuleType("verita_disputes.formats.example_bank")
    exec(blocks[0], module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    template: dict[str, Any] = {"__file__": __file__, "__name__": "docs_template"}
    exec(blocks[1], template)
    template["test_example_bank_settlement"]()
    both = ParserRegistry([*default_registry().all(), module.SETTLEMENT])  # and no built-in layout claims it
    sample = Path(__file__).parent / "fixtures" / "example_bank_settlement.txt"
    assert both.pick(SourceFile(sample.name, sample.read_bytes())) is module.SETTLEMENT

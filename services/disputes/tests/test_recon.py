"""Reconciliation rules and turnaround clocks."""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from sandbox import ROOT
from sandbox.disputes_data import sample_files
from verita_disputes import Outcome, Rail, Scenario, Sources, TatTable, reconcile

BASE = date(2026, 12, 24)


@pytest.fixture
def sources() -> Sources:
    s = Sources()
    f = sample_files(BASE)
    s.load("ledger_day.csv", f["ledger_day.csv"])
    s.load("gateway_day.csv", f["gateway_day.csv"])
    s.load("switch_day.jsonl", f["switch_day.jsonl"])
    s.load("settlement_day.csv", f["settlement_day.csv"])
    return s


@pytest.mark.parametrize(("utr", "outcome", "rule"), [
    ("UTR1001", Outcome.NOT_CREDITED, "RC-5"),
    ("UTR1002", Outcome.CREDITED, "RC-3"),
    ("UTR1003", Outcome.ALREADY_REVERSED, "RC-1"),
    ("UTR1004", Outcome.PENDING, "RC-8"),
    ("UTR1005", Outcome.CONFLICT, "RC-4"),
    ("UTR1006", Outcome.CONFLICT, "RC-2"),
    ("UTR1007", Outcome.NOT_FOUND, "RC-0"),
    ("UTR1008", Outcome.NOT_CREDITED, "RC-7"),
])
def test_outcomes(sources: Sources, utr: str, outcome: Outcome, rule: str) -> None:
    r = reconcile(sources.for_reference(utr))
    assert (r.outcome, r.rule) == (outcome, rule)


def test_findings_point_at_exact_file_lines(sources: Sources) -> None:
    r = reconcile(sources.for_reference("UTR1001"))
    refs = r.findings[0].evidence
    assert "ledger:ledger_day.csv#2" in refs and any(x.startswith("settlement:settlement_day.csv#") for x in refs)
    assert all(rec.file_sha256 == sources.files[rec.file] for rec in r.records)
    assert r.statuses == {"ledger": "debited", "gateway": "failed", "switch": "failed", "settlement": "not_credited"}


def test_rrn_matches_when_utr_differs(sources: Sources) -> None:
    rrn = next(x.rrn for x in sources.records if x.utr == "UTR1002" and x.rrn)
    assert {x.source for x in sources.for_reference("", rrn)} >= {"gateway", "switch", "settlement"}


def test_gateway_success_but_settlement_returned_is_a_conflict() -> None:
    s = Sources()
    s.load("l.csv", b"txn_id,utr,customer_id,amount,status,posted_at,rail\n1,U9,c,100.00,DEBIT,2026-12-24,upi_p2p")
    s.load("g.csv", b"utr,rrn,amount,status,updated_at\nU9,,100.00,SUCCESS,")
    s.load("s.csv", b"utr,rrn,amount,credit_status,settlement_date\nU9,,100.00,R,")
    assert reconcile(s.for_reference("U9")).rule == "RC-6"


def test_tat_table_matches_the_directions() -> None:
    tat = TatTable.load(Path(ROOT) / "policies" / "regulatory" / "rbi-dpcp-2026.yaml")
    now = datetime(2026, 12, 28, 9, tzinfo=ZoneInfo("Asia/Kolkata"))
    upi = tat.deadline(Rail.UPI_P2P, Scenario.BENEFICIARY_NOT_CREDITED, date(2026, 12, 24), now=now)
    assert upi and upi.due == date(2026, 12, 25) and upi.days_late == 3 and upi.compensation_due == 300
    assert "RBI/DPSS/2026-27/484" in upi.reference
    p2m = tat.deadline(Rail.UPI_P2M, Scenario.MERCHANT_NOT_CONFIRMED, date(2026, 12, 24), now=now)
    assert p2m and p2m.due == date(2026, 12, 29) and p2m.days_late == 0 and p2m.days_left == 1
    stopped = tat.deadline(Rail.ATM, Scenario.CASH_NOT_DISPENSED, date(2026, 12, 1), now=now,
                           resolved_on=date(2026, 12, 8))
    assert stopped and stopped.days_late == 2 and stopped.compensation_due == 200


def test_every_turnaround_row_says_where_it_comes_from() -> None:
    doc = yaml.safe_load((Path(ROOT) / "policies" / "regulatory" / "rbi-dpcp-2026.yaml").read_text(encoding="utf-8"))
    sources = [r["source"] for r in doc["rules"]]
    assert all(re.fullmatch(re.escape(doc["reference"]) + r", Table 1, Sl\. no\. \d+\([a-z]\)", x) for x in sources)
    assert len(set(sources)) == len(sources)
    assert all(r.get("unverified", True) is True for r in doc["rules"])  # drop the field once checked, never `false`


def test_unknown_rail_scenario_has_no_clock() -> None:
    tat = TatTable.load(Path(ROOT) / "policies" / "regulatory" / "rbi-dpcp-2026.yaml")
    assert tat.deadline(Rail.ATM, Scenario.MERCHANT_NOT_CONFIRMED, date(2026, 12, 1)) is None

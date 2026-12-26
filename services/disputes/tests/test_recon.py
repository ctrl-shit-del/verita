"""Reconciliation rules and turnaround clocks."""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta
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
    assert r.statuses == {"ledger": "debited", "gateway": "failed", "switch": "failed", "settlement": "returned"}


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


DOC = Path(ROOT) / "policies" / "regulatory" / "rbi-dpcp-2026.yaml"
TABLE_1 = [  # Sl. no., rail, scenario, n in T + n; read from the PDF, not from the YAML
    ("1(a)", "atm", "cash_not_dispensed", 5),
    ("2(a)", "card_to_card", "beneficiary_not_credited", 1),
    ("2(b)", "card_pos", "merchant_not_confirmed", 5),
    ("2(c)", "card_not_present", "merchant_not_confirmed", 5),
    ("3(a)", "imps", "beneficiary_not_credited", 1),
    ("4(a)", "upi_p2p", "beneficiary_not_credited", 1),
    ("4(b)", "upi_p2m", "merchant_not_confirmed", 5),
    ("5(a)", "aeps", "merchant_not_confirmed", 5),
    ("5(b)", "aeps", "beneficiary_not_credited", 5),
    ("6(a)", "apbs", "beneficiary_not_credited", 1),
    ("7(a)", "nach", "beneficiary_not_credited", 1),
    ("7(b)", "nach", "debit_after_revocation", 1),
    ("8(b)", "ppi_on_us", "beneficiary_not_credited", 1),
    ("8(b)", "ppi_on_us", "merchant_not_confirmed", 1),
]


@pytest.mark.parametrize(("sl", "rail", "scenario", "days"), TABLE_1)
def test_every_row_of_table_1(sl: str, rail: str, scenario: str, days: int) -> None:
    paid = date(2026, 12, 25)  # a Friday and a holiday: T is a calendar date, so neither moves the deadline
    tat = TatTable.load(DOC)
    d = tat.deadline(Rail(rail), Scenario(scenario), paid, resolved_on=paid + timedelta(days=days + 2))
    assert d and d.reference == f"RBI/DPSS/2026-27/484, Table 1, Sl. no. {sl}" and f"Sl. no. {sl}" in d.citation
    assert (d.t, d.tat_days, d.due) == (paid, days, paid + timedelta(days=days))
    assert (d.days_late, d.compensation_due) == (2, 200)


def test_the_table_is_complete_and_checked_against_the_pdf_in_the_repository() -> None:
    doc = yaml.safe_load(DOC.read_text(encoding="utf-8"))
    assert hashlib.sha256((Path(ROOT) / doc["document"]).read_bytes()).hexdigest() == doc["document_sha256"]
    assert all(r["verified"] is True for r in doc["rules"])
    rows = [(re.fullmatch(re.escape(doc["reference"]) + r", Table 1, Sl\. no\. (\d\([a-z]\))", r["source"])[1], r)
            for r in doc["rules"]]
    assert {sl for sl, _ in rows} == {sl for sl, *_ in TABLE_1} | {"8(a)"}
    assert sorted((sl, r["rail"], r["scenario"], r["tat_days"]) for sl, r in rows if "inherits" not in r) \
        == sorted(TABLE_1)
    assert all(r["t"] == "calendar_date" for r in doc["rules"] if "inherits" not in r)
    doc["rules"][0]["t"] = "banking_day"
    with pytest.raises(ValueError, match="calendar date"):
        TatTable(doc)


PARTIES = [  # who must act (True: Table 1 names them) and who is paid
    ("1(a)", "atm", "cash_not_dispensed", "issuer", False, "account_holder", "Sl. no. 1(a), column IV"),
    ("2(a)", "card_to_card", "beneficiary_not_credited", "beneficiary_bank", False, "beneficiary", "4.4(a)"),
    ("2(b)", "card_pos", "merchant_not_confirmed", "acquirer", False, "account_holder", "4.8"),
    ("2(c)", "card_not_present", "merchant_not_confirmed", "acquirer", False, "account_holder", "4.8"),
    ("3(a)", "imps", "beneficiary_not_credited", "beneficiary_bank", True, "beneficiary", "4.4(a)"),
    ("4(a)", "upi_p2p", "beneficiary_not_credited", "beneficiary_bank", True, "beneficiary", "4.4(a)"),
    ("4(b)", "upi_p2m", "merchant_not_confirmed", "acquirer", False, "account_holder", "4.8"),
    ("5(a)", "aeps", "merchant_not_confirmed", "acquirer", True, "account_holder", "4.8"),
    ("5(b)", "aeps", "beneficiary_not_credited", "acquirer", True, "beneficiary", "4.4(a)"),
    ("6(a)", "apbs", "beneficiary_not_credited", "beneficiary_bank", True, "beneficiary", "4.4(a)"),
    ("7(a)", "nach", "beneficiary_not_credited", "beneficiary_bank", True, "beneficiary", "4.4(a)"),
    ("7(b)", "nach", "debit_after_revocation", "customer_bank", True, "account_holder", "4.8"),
    ("8(b)", "ppi_on_us", "beneficiary_not_credited", "issuer", False, "beneficiary", "4.4(a)"),
    ("8(b)", "ppi_on_us", "merchant_not_confirmed", "issuer", False, "account_holder", "4.8"),
]


@pytest.mark.parametrize(("sl", "rail", "scenario", "party", "named", "payee", "paid_by"), PARTIES)
def test_who_must_act_and_who_is_paid(sl: str, rail: str, scenario: str, party: str, named: bool, payee: str,
                                      paid_by: str) -> None:
    d = TatTable.load(DOC).deadline(Rail(rail), Scenario(scenario), date(2026, 12, 24))
    assert d and (d.obligated_party, d.compensation_payee) == (party, payee)
    assert d.obligated_party_basis.startswith(f"Table 1, Sl. no. {sl}, column III" if named else "our reading, ")
    assert d.inferred is not named and paid_by in d.compensation_payee_basis


@pytest.mark.parametrize("rail", ["card_to_card", "imps", "upi_p2p", "aeps", "apbs", "nach", "ppi_on_us"])
def test_a_delay_at_the_originators_end_is_paid_to_the_originator(rail: str) -> None:
    tat, t = TatTable.load(DOC), date(2026, 12, 24)
    usual = tat.deadline(Rail(rail), Scenario.BENEFICIARY_NOT_CREDITED, t)
    d = tat.deadline(Rail(rail), Scenario.ORIGINATOR_DELAY, t)
    assert usual and d and d.due == usual.due and "4.4(b)" in d.citation
    assert (d.obligated_party, d.compensation_payee) == ("originator_bank", "originator")
    assert d.inferred and "4.4(b)" in d.obligated_party_basis and "4.4(b)" in d.compensation_payee_basis


def test_an_off_us_wallet_payment_has_the_clock_of_the_rail_it_rode_on() -> None:
    tat, t = TatTable.load(DOC), date(2026, 12, 24)
    upi = tat.deadline(Rail.PPI_OFF_US, Scenario.BENEFICIARY_NOT_CREDITED, t, rode_on=Rail.UPI_P2P)
    card = tat.deadline(Rail.PPI_OFF_US, Scenario.MERCHANT_NOT_CONFIRMED, t, rode_on=Rail.CARD_NOT_PRESENT)
    assert upi and card and (upi.due, card.due) == (date(2026, 12, 25), date(2026, 12, 29))
    assert upi.rule_id == "DPCP-PPI-OFF-US/DPCP-UPI-P2P"
    assert "Sl. no. 8(a)" in upi.reference and "Sl. no. 4(a)" in upi.reference
    assert tat.deadline(Rail.PPI_OFF_US, Scenario.BENEFICIARY_NOT_CREDITED, t) is None  # nobody knows the rail


def test_t_is_the_calendar_date_in_india() -> None:
    """Regression: the date was read in the file's own timezone, so a late evening in UTC counted a day too early."""
    tat = TatTable.load(DOC)
    assert tat.day_of("2026-12-24T19:30:00Z") == date(2026, 12, 25)  # 01:00 in India
    assert tat.day_of("2026-12-24T23:30:00+05:30") == tat.day_of("2026-12-24") == date(2026, 12, 24)
    assert tat.day_of("") is None and tat.day_of("soon") is None


def test_unknown_rail_scenario_has_no_clock() -> None:
    tat = TatTable.load(Path(ROOT) / "policies" / "regulatory" / "rbi-dpcp-2026.yaml")
    assert tat.deadline(Rail.ATM, Scenario.MERCHANT_NOT_CONFIRMED, date(2026, 12, 1)) is None

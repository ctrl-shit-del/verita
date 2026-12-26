"""Turnaround-time clocks from regulation stored as data (policies/regulatory/*.yaml)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .models import DEFAULT_SCENARIO, Deadline, Party, Payee, Rail, Scenario


@dataclass(frozen=True)
class TatRule:
    id: str
    rail: Rail
    scenario: Scenario
    tat_days: int
    compensation_per_day: int
    obligated_party: Party | None  # None only for the row that inherits all of it
    obligated_party_basis: str
    compensation_payee: Payee | None
    compensation_payee_basis: str
    expected_action: str
    citation: str
    source: str  # the Directions and the line in Table 1
    inferred: bool = False  # Table 1 doesn't name the obligated party; the basis says how we got to it


class TatTable:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.id = str(doc["id"])
        self.title = str(doc["title"])
        self.reference = str(doc["reference"])
        self.tz = ZoneInfo(str(doc.get("timezone", "Asia/Kolkata")))
        self.escalation = " ".join(str(doc.get("escalation", {}).get("text", "")).split())
        self.rules: dict[tuple[Rail, Scenario], TatRule] = {}
        self.inherits: TatRule | None = None  # off-us wallet payments: the row of the rail they rode on applies
        for r in doc["rules"]:
            if r.get("inherits") == "rode_on":
                self.inherits = TatRule(str(r["id"]), Rail(r["rail"]), DEFAULT_SCENARIO[Rail(r["rail"])], 0, 0,
                                        None, "", None, "", "",
                                        str(r["citation"]), str(r["source"]))
                continue
            if r.get("t") != "calendar_date":
                raise ValueError(f"{r['id']}: T must be the calendar date of the payment (t: calendar_date)")
            rule = TatRule(str(r["id"]), Rail(r["rail"]), Scenario(r["scenario"]), int(r["tat_days"]),
                           int(r["compensation_per_day"]), Party(r["obligated_party"]), str(r["obligated_party_basis"]),
                           Payee(r["compensation_payee"]), str(r["compensation_payee_basis"]),
                           str(r["expected_action"]), str(r["citation"]), str(r["source"]),
                           r.get("inferred", False) is True)
            key = (rule.rail, rule.scenario)
            if key in self.rules:
                raise ValueError(f"duplicate turnaround rule for {key}")
            self.rules[key] = rule
            if late := r.get("originator_delay"):  # same time and amount, other parties
                self.rules.setdefault((rule.rail, Scenario.ORIGINATOR_DELAY), replace(
                    rule, id=f"{rule.id}-ORIGINATOR", scenario=Scenario.ORIGINATOR_DELAY,
                    citation=f"{rule.citation}; delay at the originator bank's end, para 4.4(b)",
                    obligated_party=Party(late["obligated_party"]), obligated_party_basis=str(late["basis"]),
                    inferred=late.get("inferred", False) is True,
                    compensation_payee=Payee(late["compensation_payee"]), compensation_payee_basis=str(late["basis"])))

    @classmethod
    def load(cls, path: str | Path) -> TatTable:
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def today(self, now: datetime | None = None) -> date:
        return (now or datetime.now(self.tz)).astimezone(self.tz).date()

    def day_of(self, at: str) -> date | None:
        """The calendar date in India of a time in a source file. A time without a zone is taken as Indian time."""
        try:
            when = datetime.fromisoformat(at.replace("Z", "+00:00")) if at else None
        except ValueError:
            return None
        if when is None:
            return None
        return self.today(when) if when.tzinfo else when.date()

    def rule(self, rail: Rail, scenario: Scenario, rode_on: Rail | None = None) -> TatRule | None:
        """The row for this failure. An off-us wallet payment has the row of the rail it rode on, and none while nobody
        knows which that was."""
        top = self.inherits
        if top is None or rail is not top.rail:
            return self.rules.get((rail, scenario))
        base = self.rules.get((rode_on, scenario)) if rode_on else None
        return replace(base, id=f"{top.id}/{base.id}", citation=f"{top.citation}; {base.citation}",
                       source=f"{top.source}; {base.source}") if base else None

    def deadline(self, rail: Rail, scenario: Scenario, txn_date: date, *, resolved_on: date | None = None,
                 now: datetime | None = None, rode_on: Rail | None = None) -> Deadline | None:
        rule = self.rule(rail, scenario, rode_on)
        if rule is None:
            return None
        due = txn_date + timedelta(days=rule.tat_days)
        ref_day = resolved_on or self.today(now)
        late = max(0, (ref_day - due).days)
        return Deadline(rule_id=rule.id, citation=f"{self.title}, {rule.citation}", reference=rule.source,
                        t=txn_date, tat_days=rule.tat_days, due=due,
                        days_left=(due - self.today(now)).days, days_late=late,
                        compensation_per_day=rule.compensation_per_day,
                        compensation_due=late * rule.compensation_per_day, obligated_party=rule.obligated_party or "",
                        obligated_party_basis=rule.obligated_party_basis, inferred=rule.inferred,
                        compensation_payee=rule.compensation_payee or "",
                        compensation_payee_basis=rule.compensation_payee_basis)

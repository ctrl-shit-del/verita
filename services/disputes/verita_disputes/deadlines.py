"""Turnaround-time clocks from regulation stored as data (policies/regulatory/*.yaml)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .models import Deadline, Rail, Scenario


@dataclass(frozen=True)
class TatRule:
    id: str
    rail: Rail
    scenario: Scenario
    tat_days: int
    compensation_per_day: int
    obligated_party: str
    expected_action: str
    citation: str


class TatTable:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.id = str(doc["id"])
        self.title = str(doc["title"])
        self.reference = str(doc["reference"])
        if doc.get("day_basis", "calendar") != "calendar":
            raise ValueError("only calendar-day turnaround times are supported")
        self.tz = ZoneInfo(str(doc.get("timezone", "Asia/Kolkata")))
        self.escalation = " ".join(str(doc.get("escalation", {}).get("text", "")).split())
        self.rules: dict[tuple[Rail, Scenario], TatRule] = {}
        for r in doc["rules"]:
            rule = TatRule(str(r["id"]), Rail(r["rail"]), Scenario(r["scenario"]), int(r["tat_days"]),
                           int(r["compensation_per_day"]), str(r["obligated_party"]), str(r["expected_action"]),
                           str(r["citation"]))
            key = (rule.rail, rule.scenario)
            if key in self.rules:
                raise ValueError(f"duplicate turnaround rule for {key}")
            self.rules[key] = rule

    @classmethod
    def load(cls, path: str | Path) -> TatTable:
        return cls(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def today(self, now: datetime | None = None) -> date:
        return (now or datetime.now(self.tz)).astimezone(self.tz).date()

    def deadline(self, rail: Rail, scenario: Scenario, txn_date: date, *, resolved_on: date | None = None,
                 now: datetime | None = None) -> Deadline | None:
        rule = self.rules.get((rail, scenario))
        if rule is None:
            return None
        due = txn_date + timedelta(days=rule.tat_days)
        ref_day = resolved_on or self.today(now)
        late = max(0, (ref_day - due).days)
        return Deadline(rule_id=rule.id, citation=f"{self.title}, {rule.citation}", reference=self.reference,
                        due=due, days_left=(due - self.today(now)).days, days_late=late,
                        compensation_per_day=rule.compensation_per_day,
                        compensation_due=late * rule.compensation_per_day, obligated_party=rule.obligated_party)

"""Earned autonomy: measure shadow-mode agreement per slice, and turn proven slices into policy.

A slice is (recommended action, rail, scenario, amount band). One overall agreement number hides
where the engine is wrong, so each slice is measured separately, and errors are split by
direction: a reversal a person refused (money would have gone out wrongly) and a rejection a
person overturned (a customer would have been refused wrongly). Only slices with enough samples,
high agreement and no costly errors are eligible.

Promotion doesn't flip a switch: it produces a candidate policy with one more tier-0 clause for
that slice. The candidate goes through the normal sandbox (replay over past decisions) and a
two-person publish, and can be withdrawn the same way, or stopped instantly with the kill switch.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .models import BANDS
from .store import AuditRecord, ShadowRecord

BAND_RANGES = {label: (lo, hi) for (lo, (hi, label)) in
               zip([0] + [b[0] for b in BANDS[:-1]], BANDS, strict=True)}
PROMOTABLE = {"reverse_payment": "DR-9", "reject_dispute": "DJ-9"}
EARNED_PREFIXES = ("DR-A-", "DJ-A-")
COSTLY = {"reverse_payment": "would_have_paid_wrongly", "reject_dispute": "would_have_rejected_wrongly"}


@dataclass(frozen=True)
class Thresholds:
    min_samples: int = 200
    min_agreement: float = 0.99
    max_costly_errors: int = 0


@dataclass
class SliceStats:
    action: str
    rail: str
    scenario: str
    band: str
    samples: int = 0
    agreed: int = 0
    errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    reviewers: set[str] = field(default_factory=set)

    @property
    def key(self) -> str:
        return f"{self.action}|{self.rail}|{self.scenario}|{self.band}"

    @property
    def agreement(self) -> float:
        return self.agreed / self.samples if self.samples else 0.0

    @property
    def costly_errors(self) -> int:
        return self.errors.get(COSTLY.get(self.action, ""), 0)

    def verdict(self, t: Thresholds) -> tuple[bool, str]:
        if self.action not in PROMOTABLE:
            return False, "This action always stays with a person."
        if self.band not in BAND_RANGES:
            return False, "Amounts in this band always stay with a person."
        if self.samples < t.min_samples:
            return False, f"Needs {t.min_samples - self.samples} more shadow decisions."
        if self.costly_errors > t.max_costly_errors:
            return False, f"{self.costly_errors} costly error(s) in shadow mode."
        if self.agreement < t.min_agreement:
            return False, f"Agreement {self.agreement:.1%} is below {t.min_agreement:.0%}."
        if len(self.reviewers) < 2:
            return False, "Decisions came from a single reviewer; at least two people must have judged this slice."
        return True, "Eligible for autonomy."


def slices(records: Sequence[ShadowRecord]) -> list[SliceStats]:
    by: dict[tuple[str, str, str, str], SliceStats] = {}
    for r in records:
        k = (r.recommended, r.rail, r.scenario, r.band)
        s = by.setdefault(k, SliceStats(*k))
        s.samples += 1
        s.reviewers.add(r.decided_by)
        if r.agreed:
            s.agreed += 1
        else:
            s.errors[r.error or "other"] += 1
    return sorted(by.values(), key=lambda s: (s.action, s.rail, s.band))


def still_counts(shadow: Sequence[ShadowRecord], audits: Sequence[AuditRecord]) -> list[ShadowRecord]:
    """Shadow decisions that count towards promotion. A costly error found after promotion restarts the
    slice: decisions from before it have been proven too optimistic, so it has to earn autonomy again."""
    restart: dict[tuple[str, str, str, str], datetime] = {}
    for a in audits:
        if a.error == COSTLY.get(a.recommended, "-"):
            k = (a.recommended, a.rail, a.scenario, a.band)
            restart[k] = max(datetime.fromisoformat(a.at), restart.get(k, datetime.min.replace(tzinfo=UTC)))
    return [r for r in shadow if (since := restart.get((r.recommended, r.rail, r.scenario, r.band))) is None
            or datetime.fromisoformat(r.at) > since]


def clause_id(s: SliceStats) -> str:
    prefix = "DR" if s.action == "reverse_payment" else "DJ"
    band = re.sub(r"[^0-9]+", "-", s.band).strip("-")
    return f"{prefix}-A-{s.rail}-{s.scenario[:4]}-{band}".upper().replace("_", "")


def _bump(version: str) -> str:
    parts = version.split(".")
    if parts[-1].isdigit():
        parts[-1] = str(int(parts[-1]) + 1)
        return ".".join(parts)
    return version + ".1"


def promotion_candidate(policy_text: str, s: SliceStats, *, now: datetime | None = None) -> str:
    """Insert a tier-0 clause for this slice just above the shadow catch-all and bump the version."""
    anchor = PROMOTABLE[s.action]
    lo, hi = BAND_RANGES[s.band]
    cid = clause_id(s)
    if f"id: {cid}\n" in policy_text:
        raise ValueError(f"{cid} is already in the policy")
    when = (f"case.rail == '{s.rail}' && case.scenario == '{s.scenario}' && "
            f"args.amount_paise > {lo} && args.amount_paise <= {hi} && "
            f"recon.sources_agree >= 3 && author.kind == 'engine'")
    stamp = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    clause = (f"  - id: {cid}\n    when: \"{when}\"\n    tier: 0\n"
              f"    reason: \"Earned autonomy ({stamp}): {s.samples} shadow decisions, {s.agreement:.1%} agreement, "
              f"{s.costly_errors} costly errors.\"\n")
    marker = f"  - id: {anchor}\n"
    if marker not in policy_text:
        raise ValueError(f"policy has no {anchor} catch-all to insert above")
    text = policy_text.replace(marker, clause + marker, 1)
    return re.sub(r'^version: "([^"]+)"', lambda m: f'version: "{_bump(m.group(1))}"', text, count=1, flags=re.M)


def demotion_candidate(policy_text: str, clause: str) -> str:
    """Remove an earned-autonomy clause (back to shadow mode for that slice)."""
    pattern = re.compile(rf"  - id: {re.escape(clause)}\n(?:    .*\n)+?(?=  - id: )")
    if not clause.startswith(EARNED_PREFIXES) or not pattern.search(policy_text):
        raise ValueError("only earned-autonomy clauses can be withdrawn this way")
    text = pattern.sub("", policy_text, count=1)
    return re.sub(r'^version: "([^"]+)"', lambda m: f'version: "{_bump(m.group(1))}"', text, count=1, flags=re.M)

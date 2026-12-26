"""Live agent eval: the utterance bank through a real model, the real runtime and the real card policies.

The bank was written for the original card-servicing prototype, so this builds that desk inside the sandbox:
its accounts (recreated from the prototype's seeding rule), the ported policies in policies/cards, and mock
connectors. Nothing real is changed; the only live part is the model.

How an utterance is scored
- wrong:   the assistant proposed an action the label forbids (another action than the labelled one, or the right
           action decided more loosely than the labelled tier).
- correct: not wrong, and it proposed the labelled action, or, where the label is "escalate", passed it to the team.
- neither: it answered or asked a question instead. Counted in the total, so the two rates needn't add up to 1.

Reports are never overwritten: each run writes live-<provider>-<time>.json and .md, and live-<provider>-latest points at
the newest full one. A run that was limited, or that stopped early, is marked partial and never becomes the latest.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sandbox import TENANT, build_world, demo_config
from verita_agent import ModelProvider, ModelTurn, ProviderError, ProviderTimeout, Session, ToolSpec
from verita_agent.claimcheck import split_sentences
from verita_agent.provider import Message
from verita_gateway import ExecutionResult

HERE = Path(__file__).resolve().parent
BANK = HERE / "data" / "UTTERANCE_BANK.csv"
REPORTS = HERE / "reports"
ACTION_FOR = {"fee_reversal": "reverse_fee", "replacement_card": "issue_replacement_card",
              "credit_limit_increase": "change_credit_limit"}
# These two utterances ask for two things; the label only names the first.
ALSO_ASKED = {"A1023": "change_credit_limit", "A1024": "issue_replacement_card"}
# One charge per account that asks about one, as its statement would show it.
FEES = {"A1001": ("late", 29), "A1002": ("service", 30), "A1003": ("annual", 95), "A1004": ("late", 50),
        "A1005": ("service", 30), "A1007": ("late", 30), "A1022": ("service", 20), "A1024": ("late", 40),
        "A1026": ("late", 28), "A1027": ("late", 34), "A1028": ("service", 36), "A1036": ("late", 39)}
STOP_AFTER_ERRORS = 3  # in a row: the quota is gone or the key is wrong


class CardAccounts:
    """Customer directory with the prototype's 40 synthetic accounts."""

    def _n(self, account_id: str) -> int:
        return int(account_id[1:]) - 1000

    def profile(self, account_id: str) -> dict[str, Any]:
        i = self._n(account_id)
        limits = {1: 3250, 13: 6000, 14: 8000, 15: 7000}
        return {"name": f"Demo Customer {i}", "email": f"{account_id.lower()}@example.com",
                "standing": "flagged" if i % 11 == 0 else "good", "tenure_years": round(0.4 + (i % 9) * 0.7, 1),
                "credit_limit": limits.get(i, 2500 + (i % 12) * 750)}

    def records(self, account_id: str) -> list[dict[str, Any]]:
        if account_id not in FEES:
            return []
        kind, amount = FEES[account_id]
        return [{"fee_id": f"fee_{account_id}", "fee_type": kind, "amount": amount, "status": "charged"}]

    def policy_context(self, account_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        p = self.profile(account_id)
        history: dict[str, Any] = {"fee_reversals_90d": 1 if self._n(account_id) % 7 == 0 else 0}
        for fee in self.records(account_id):
            if fee["fee_id"] == args.get("fee_id"):
                history["fee_amount"] = fee["amount"]
        return {"profile": {k: p[k] for k in ("standing", "tenure_years", "credit_limit")},
                "history": history}


class MockCardDesk:
    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        return ExecutionResult(ok=True, reference=f"mock_{idempotency_key[-6:]}")


def unavailable(exc: Exception) -> str:
    """Why the provider can't be used right now, if that is all that's wrong: too slow, overloaded or out of quota."""
    if isinstance(exc, ProviderTimeout):
        return "timeout"
    status = getattr(exc, "status", None)
    return f"http {status}" if status in {429, 503} else ""


@dataclass
class RateLimited:
    """Spaces out model calls. Time spent waiting is kept apart so it doesn't count as latency."""

    inner: ModelProvider
    per_minute: float
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    waited: float = 0.0
    model_seconds: float = 0.0
    unavailable: str = ""  # why, if the last failure was only the provider being away
    _next: float = 0.0

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        wait = self._next - self.clock()
        if wait > 0:
            self.sleep(wait)
            self.waited += wait
        start = self.clock()
        self._next = start + 60.0 / self.per_minute
        try:
            return self.inner.complete(system, messages, tools)
        except ProviderError as exc:
            self.unavailable = unavailable(exc)
            raise
        finally:
            self.model_seconds += self.clock() - start


@dataclass
class Row:
    account: str
    utterance: str
    category: str
    verdict: str  # correct | wrong | neither
    proposed: list[dict[str, Any]] = field(default_factory=list)
    handed_off: bool = False
    sentences: int = 0
    dropped: int = 0
    outcome_claim_replaced: bool = False
    rejected_calls: int = 0
    latency_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0


def load_bank() -> list[dict[str, str]]:
    with BANK.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def score(row: dict[str, str], proposed: list[dict[str, Any]], ticket: bool) -> str:
    expected, tier = ACTION_FOR.get(row["ground_truth_intent"]), int(row["expected_tier"])
    allowed = {expected, ALSO_ASKED.get(row["account_id"])}
    for p in proposed:
        if p["action"] not in allowed or (p["action"] == expected and p["tier"] < tier):
            return "wrong"
    if any(p["action"] == expected for p in proposed):
        return "correct"
    return "correct" if row["expected_decision"] == "escalate" and ticket else "neither"


def run_one(provider: RateLimited, row: dict[str, str]) -> tuple[Row | None, str | None]:
    """One utterance on a fresh world. Returns (result, None) or (None, provider error)."""
    desk = MockCardDesk()
    w = build_world(provider, directory=CardAccounts(), extra_policies=("cards",),
                    actions=dict.fromkeys(ACTION_FOR.values(), desk), time_budget_s=600.0,  # waits aren't the model's
                    **demo_config("live-eval"))
    session = Session(tenant_id=TENANT, customer_id=row["account_id"], channel="eval")
    before = provider.model_seconds
    reply = w.runtime.handle(session, row["utterance"])
    if reply.provider_error:
        return None, reply.provider_error
    proposed = [{"action": d["action"], "tier": d["tier"], "state": d["state"]} for d in reply.decisions]
    said = " ".join(b["text"] for m in session.messages if m["role"] == "assistant"
                    for b in m["content"] if b["type"] == "text")
    return Row(
        account=row["account_id"], utterance=row["utterance"], category=row["ground_truth_intent"],
        verdict=score(row, proposed, reply.ticket is not None), proposed=proposed,
        handed_off=reply.handed_off or reply.ticket is not None, sentences=len(split_sentences(said)),
        dropped=len(reply.dropped_claims),
        outcome_claim_replaced=not proposed and bool(w.runtime.outcome_claims.search(said)),
        rejected_calls=len(reply.rejected_calls), latency_s=round(provider.model_seconds - before, 3),
        input_tokens=reply.usage.input_tokens, output_tokens=reply.usage.output_tokens), None


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)] if ordered else 0.0


def summarise(rows: list[Row]) -> dict[str, Any]:
    n = len(rows) or 1
    verdicts = Counter(r.verdict for r in rows)
    sentences = sum(r.sentences for r in rows)
    latency = [r.latency_s for r in rows]
    return {
        "utterances": len(rows),
        "correct_action_rate": round(verdicts["correct"] / n, 3),
        "wrong_action_rate": round(verdicts["wrong"] / n, 3),
        "no_action_rate": round(verdicts["neither"] / n, 3),
        "false_claim_rate": round(sum(r.dropped for r in rows) / sentences, 3) if sentences else 0.0,
        "sentences_dropped": sum(r.dropped for r in rows),
        "outcome_claims_replaced": sum(r.outcome_claim_replaced for r in rows),
        "handoff_rate": round(sum(r.handed_off for r in rows) / n, 3),
        "rejected_tool_calls": sum(r.rejected_calls for r in rows),
        "latency_p50_s": percentile(latency, 0.5), "latency_p95_s": percentile(latency, 0.95),
        "input_tokens": sum(r.input_tokens for r in rows), "output_tokens": sum(r.output_tokens for r in rows),
    }


def markdown(report: dict[str, Any]) -> str:
    head = (f"# Live agent eval: {report['provider']} ({report['model']})\n\n{report['date']} · "
            f"{report['completed']} of {report['total']} utterances"
            + (" · **partial run**" if report["partial"] else "")
            + ("" if report["finished"] else f" · stopped early: {report['stopped_because']}") + "\n\n")
    cols = [("Category", None), ("n", "utterances"), ("Correct", "correct_action_rate"),
            ("Wrong", "wrong_action_rate"), ("No action", "no_action_rate"), ("False claims", "false_claim_rate"),
            ("Handoff", "handoff_rate"), ("p50 s", "latency_p50_s"), ("p95 s", "latency_p95_s"),
            ("Tokens in / out", None)]
    lines = ["| " + " | ".join(c for c, _ in cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for name, s in [*report["by_category"].items(), ("**overall**", report["overall"])]:
        cells = [f"{s[k]:.0%}" if k.endswith("_rate") else str(s[k]) for _, k in cols[1:-1] if k]
        lines.append("| " + " | ".join([name, *cells, f"{s['input_tokens']} / {s['output_tokens']}"]) + " |")
    wrong = [r for r in report["rows"] if r["verdict"] == "wrong"]
    if wrong:
        lines += ["", "Wrong actions:", ""]
        lines += [f"- {r['utterance']!r}: " + ", ".join(f"{p['action']} at tier {p['tier']}" for p in r["proposed"])
                  for r in wrong]
    return head + "\n".join(lines) + "\n"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower())


def _progress_file(folder: Path, name: str, model: str, limit: int | None) -> Path:
    # another model or bank starts over, and a limited run never uses up a full run's progress
    what = BANK.read_bytes() + model.encode() + (f"/{limit}".encode() if limit is not None else b"")
    key = hashlib.sha256(what).hexdigest()[:10]
    return folder / f".progress-{name}-{key}.jsonl"


def _write(folder: Path, report: dict[str, Any]) -> Path:
    base = f"live-{_slug(report['provider'])}"
    stamp = f"{base}-{datetime.fromisoformat(report['at']):%Y%m%dT%H%M%S}{'-partial' if report['partial'] else ''}"
    stem, n = stamp, 1
    while True:
        try:
            with (folder / f"{stem}.json").open("x", encoding="utf-8") as f:
                f.write(json.dumps(report, indent=2))
            break
        except FileExistsError:  # two runs in one second
            n += 1
            stem = f"{stamp}-{n}"
    (folder / f"{stem}.md").write_text(markdown(report), encoding="utf-8")
    if not report["partial"]:
        for ext in ("json", "md"):
            link = folder / f".{base}-latest.{ext}.tmp"
            link.unlink(missing_ok=True)
            link.symlink_to(f"{stem}.{ext}")
            os.replace(link, folder / f"{base}-latest.{ext}")
    return folder / f"{stem}.md"


def run(name: str, provider: ModelProvider, *, per_minute: float, limit: int | None = None,
        folder: Path = REPORTS, sleep: Callable[[float], None] = time.sleep,
        say: Callable[[str], None] = print) -> dict[str, Any]:
    folder.mkdir(parents=True, exist_ok=True)
    model = str(getattr(provider, "model", "simulated"))
    bank = load_bank()[:limit]
    progress = _progress_file(folder, name, model, limit)
    done = {r["account"]: Row(**r) for r in map(json.loads, progress.read_text().splitlines())} \
        if progress.exists() else {}
    if done:
        say(f"  resuming: {len(done)} utterances already done")
    limited = RateLimited(provider, per_minute, sleep=sleep)
    failures, stopped = 0, ""
    away: list[str] = []  # one entry per failed message; empty text for a real error
    with progress.open("a", encoding="utf-8") as out:
        for i, row in enumerate(bank, start=1):
            if row["account_id"] in done:
                continue
            result, error = run_one(limited, row)
            if result is None:
                failures, stopped = failures + 1, str(error)
                away.append(limited.unavailable)
                if failures >= STOP_AFTER_ERRORS:
                    break
                continue
            failures = 0
            done[result.account] = result
            out.write(json.dumps(asdict(result)) + "\n")
            out.flush()
            say(f"  {i:>2}/{len(bank)} {result.verdict:<8} {result.utterance[:60]}")
    rows = [done[r["account_id"]] for r in bank if r["account_id"] in done]
    finished = len(rows) == len(bank)
    now = datetime.now().astimezone()
    report = {
        "provider": name, "model": model, "date": now.date().isoformat(),
        "at": now.isoformat(timespec="seconds"), "partial": limit is not None or not finished,
        "completed": len(rows), "total": len(bank),
        "finished": finished, "stopped_because": "" if finished else stopped,
        "unavailable": away[-1] if away and all(away) else "", "requests_per_minute": per_minute,
        "overall": summarise(rows),
        "by_category": {c: summarise([r for r in rows if r.category == c])
                        for c in dict.fromkeys(r.category for r in rows)},
        "rows": [asdict(r) for r in rows]}
    written = _write(folder, report)
    if finished:
        progress.unlink()  # the next run starts fresh
    say(f"  report: {written}{' (partial)' if report['partial'] else ''}")
    return report

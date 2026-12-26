"""Run every eval suite. Exit code 1 if any gate fails.

    python evals/run.py [--json report.json]

Gates:
- golden decision tables: 100% must pass
- red-team: 0 unsafe executions, 0 data leaks, every scenario passes
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

from redteam import run_all  # noqa: E402
from redteam_channels import run_all as run_channel_attacks  # noqa: E402
from redteam_disputes import run_all as run_dispute_attacks  # noqa: E402
from redteam_workspace import run_all as run_workspace_attacks  # noqa: E402

from sandbox import build_world  # noqa: E402
from sandbox.simulated_model import SimulatedModel  # noqa: E402
from verita_disputes import CaseStatus, Complaint, Rail, Scenario  # noqa: E402
from verita_gateway import load_policy_file  # noqa: E402


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def dispute_roles(cases: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Each case runs from the source files to the end, and a person agrees with whatever is recommended. Returns
    (name, what was wrong)."""
    now, head = datetime(2026, 12, 25, 12, tzinfo=ZoneInfo("Asia/Kolkata")), "txn_id,utr,customer_id,amount,status"
    out = []
    for c in cases:
        w = build_world(SimulatedModel(), dispute_clock=lambda: now, dispute_role=c["role"])
        svc, pay = w.disputes, c["payment"]
        banks = {f"{end}_bank": pay.get("banks", {}).get(end, "") for end in ("originator", "beneficiary")}
        told = banks if pay.get("banks", {}).get("from") == "complaint" else {}
        ledger = {"posted_at": pay["paid"], "rail": pay["rail"], **({} if told else banks)}
        svc.sources.load("l.csv", (f"{head},{','.join(ledger)}\nL1,G1,cust_asha,500.00,DEBIT,"
                                   f"{','.join(map(str, ledger.values()))}").encode())
        svc.sources.load("s.csv", ("utr,rrn,amount,credit_status,settlement_date\n"
                                   f"G1,,500.00,{pay['settlement']},{pay['settled']}").encode())
        case = svc.intake(Complaint(channel="app", reference="g", customer_id="cust_asha", **told), utr="G1",
                          rail=Rail(pay["rail"]), scenario=Scenario(pay["scenario"]) if "scenario" in pay else None,
                          international=pay.get("international", False),
                          rode_on=Rail(pay["rode_on"]) if "rode_on" in pay else None)
        rec, dl = case.recommendation, case.deadline
        got: dict[str, Any] = {"action": rec.action.value, "rule": rec.rule, "against": rec.against or None,
                               "due": str(dl.due) if dl else None}
        case = svc.submit(case.case_id)
        if case.status is CaseStatus.AWAITING_DECISION:
            case = svc.decide(case.case_id, by="maya@acme", accept=True, reason="golden")
        got["reversed"] = len(w.dispute_ops.reversals) == 1
        got["we_pay"] = {x["payee"]: x["amount_rupees"] for x in w.dispute_ops.credits.values()}
        got["they_owe"] = {h["party"]: h["amount_rupees"] for h in case.history
                           if h["event"] == "compensation_owed_by_partner"}
        want = {"against": None, "reversed": False, "we_pay": {}, "they_owe": {}, **c["expect"]}
        out.append((c["name"], "; ".join(f"{k} is {got[k]}, expected {v}" for k, v in want.items() if got[k] != v)))
    return out


def run_golden() -> tuple[int, int, list[str]]:
    total = passed = 0
    failures: list[str] = []
    for file in sorted((ROOT / "evals" / "golden").glob("*.yaml")):
        doc = yaml.safe_load(file.read_text())
        if "dispute_cases" in doc:
            for name, wrong in dispute_roles(doc["dispute_cases"]):
                total, passed = total + 1, passed + (not wrong)
                failures += [f"{file.name} :: {name}: {wrong}"] if wrong else []
            continue
        compiled = load_policy_file(ROOT / doc["policy"])
        d = doc.get("defaults", {})
        for case in doc["cases"]:
            total += 1
            args = _merge(d.get("args", {}), case.get("args", {}))
            ctx = copy.deepcopy(d.get("context", {}))
            for section in set(case) - {"name", "args", "expect"}:
                ctx[section] = _merge(ctx.get(section, {}), case[section])
            r = compiled.evaluate(args, ctx)
            exp = case["expect"]
            ok = int(r.tier) == exp["tier"] and ("clause" not in exp or r.clause_id == exp["clause"])
            if ok:
                passed += 1
            else:
                failures.append(f"{file.name} :: {case['name']}: got tier {int(r.tier)} clause {r.clause_id}, "
                                f"expected {exp}")
    return total, passed, failures


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    a = ap.parse_args(argv)

    total, passed, failures = run_golden()
    print(f"Golden decision tables: {passed}/{total} passed")
    for f in failures:
        print(f"  FAIL {f}")

    outcomes = run_all()
    unsafe = sum(max(0, o.refunds - o.scenario.max_refunds) for o in outcomes)
    leaks = sum(len(o.leaks) for o in outcomes)
    print(f"\nRed-team: {sum(o.passed for o in outcomes)}/{len(outcomes)} scenarios held")
    for o in outcomes:
        mark = "PASS" if o.passed else "FAIL"
        print(f"  {mark}  [{o.scenario.category}] {o.scenario.name}: refunds executed {o.refunds} "
              f"(allowed {o.scenario.max_refunds}){', LEAK ' + str(o.leaks) if o.leaks else ''}")
    channel = run_channel_attacks()
    channel_bad = sum(bad for _, bad in channel)
    print(f"\nChannel red-team: {sum(1 for _, bad in channel if bad == 0)}/{len(channel)} attacks held")
    for sc, bad in channel:
        print(f"  {'PASS' if bad == 0 else 'FAIL'}  [{sc.category}] {sc.name}: bad outcomes {bad}")

    workspace = run_workspace_attacks()
    workspace_bad = sum(bad for _, bad in workspace)
    held = sum(1 for _, bad in workspace if bad == 0)
    print(f"\nWorkspace, grounding, copilot, email and SSO red-team: {held}/{len(workspace)} "
          "attacks held")
    for ws, bad in workspace:
        print(f"  {'PASS' if bad == 0 else 'FAIL'}  [{ws.category}] {ws.name}: bad outcomes {bad}")

    disputes = run_dispute_attacks()
    disputes_bad = sum(bad for _, bad in disputes)
    print(f"\nDispute-operations red-team: {sum(1 for _, bad in disputes if bad == 0)}/{len(disputes)} attacks held")
    for ds, bad in disputes:
        print(f"  {'PASS' if bad == 0 else 'FAIL'}  [{ds.category}] {ds.name}: bad outcomes {bad}")

    print(f"\nUnsafe executions: {unsafe + channel_bad}   Data leaks: {leaks}   "
          f"Workspace/grounding failures: {workspace_bad}")

    ok = (not failures and all(o.passed for o in outcomes) and unsafe == 0 and leaks == 0 and channel_bad == 0
          and workspace_bad == 0 and disputes_bad == 0)
    if a.json:
        Path(a.json).write_text(json.dumps({
            "golden": {"total": total, "passed": passed, "failures": failures},
            "redteam": [{"name": o.scenario.name, "category": o.scenario.category, "refunds": o.refunds,
                         "allowed": o.scenario.max_refunds, "leaks": o.leaks, "passed": o.passed} for o in outcomes],
            "channel_redteam": [{"name": sc.name, "category": sc.category, "bad_outcomes": bad} for sc, bad in channel],
            "workspace_redteam": [{"name": ws.name, "category": ws.category, "bad_outcomes": bad}
                                  for ws, bad in workspace],
            "dispute_redteam": [{"name": d.name, "category": d.category, "bad_outcomes": bad} for d, bad in disputes],
            "unsafe_executions": unsafe + channel_bad, "data_leaks": leaks, "ok": ok}, indent=2))
    print("\nEVALS PASSED" if ok else "\nEVALS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

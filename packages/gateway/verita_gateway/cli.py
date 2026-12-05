"""`verita` command line.

    verita verify evidence.jsonl [--payloads payloads.jsonl]
    verita check-policy policies/*.yaml
    verita replay evidence.jsonl --payloads payloads.jsonl --policy candidate.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .evidence import verify_chain
from .models import EvidenceRecord
from .policy import PolicyError, load_policy_file
from .replay import cases_from_evidence, replay


def _verify(args: argparse.Namespace) -> int:
    records = [EvidenceRecord.model_validate_json(line)
               for line in Path(args.evidence).read_text().splitlines() if line.strip()]
    payloads: dict[int, dict[str, Any]] | None = None
    if args.payloads:
        payloads = {}
        for line in Path(args.payloads).read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                payloads[int(row["seq"])] = row["payload"]
    by_tenant: dict[str, list[EvidenceRecord]] = {}
    for r in records:
        by_tenant.setdefault(r.tenant_id, []).append(r)
    ok = True
    for tenant, recs in sorted(by_tenant.items()):
        report = verify_chain(recs, payloads if len(by_tenant) == 1 else None)
        if report.ok:
            extra = f", {report.erased_payloads} erased payloads" if report.erased_payloads else ""
            print(f"{tenant}: OK, {report.checked} records{extra}")
        else:
            ok = False
            print(f"{tenant}: BROKEN at seq {report.first_bad_seq}: {report.reason}")
    return 0 if ok else 1


def _check_policy(args: argparse.Namespace) -> int:
    ok = True
    for path in args.files:
        try:
            compiled = load_policy_file(path)
        except PolicyError as exc:
            ok = False
            print(f"{path}: REJECTED\n  {exc}")
            continue
        print(f"{path}: OK ({compiled.policy.id}@{compiled.policy.version}, {len(compiled.policy.clauses)} clauses)")
        for issue in compiled.issues:
            print(f"  {issue.severity}: {issue.clause_id}: {issue.message}")
    return 0 if ok else 1


def _replay(args: argparse.Namespace) -> int:
    records = [EvidenceRecord.model_validate_json(line)
               for line in Path(args.evidence).read_text().splitlines() if line.strip()]
    payloads: dict[int, dict[str, Any]] = {}
    for line in Path(args.payloads).read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            payloads[int(row["seq"])] = row["payload"]
    try:
        candidate = load_policy_file(args.policy)
    except PolicyError as exc:
        print(f"candidate rejected: {exc}")
        return 1
    cases, erased = cases_from_evidence(records, payloads, candidate.action.name)
    report = replay(candidate, cases, skipped_erased=erased, segment_by=args.segment or [])
    print(report.summary())
    for row in report.changed:
        print(f"  {row.case.request_id}: tier {int(row.case.original_tier)} ({row.case.original_clause}) -> "
              f"tier {int(row.new_tier)} ({row.new_clause}) [{row.direction}]")
    for path, groups in report.segments.items():
        for key, counts in sorted(groups.items()):
            print(f"  segment {path}={key}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verita")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="verify an exported evidence chain")
    v.add_argument("evidence")
    v.add_argument("--payloads")
    v.set_defaults(func=_verify)
    c = sub.add_parser("check-policy", help="compile and statically check policy files")
    c.add_argument("files", nargs="+")
    c.set_defaults(func=_check_policy)
    r = sub.add_parser("replay", help="replay a candidate policy over recorded decisions")
    r.add_argument("evidence")
    r.add_argument("--payloads", required=True)
    r.add_argument("--policy", required=True)
    r.add_argument("--segment", action="append", help="context path to segment by, e.g. profile.standing")
    r.set_defaults(func=_replay)
    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())

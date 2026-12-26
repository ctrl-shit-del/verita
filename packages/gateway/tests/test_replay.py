from __future__ import annotations

import copy
from pathlib import Path

import yaml
from gw_helpers import GOOD, POLICIES, make_gateway

from verita_gateway import DecisionRequest, Tier, compile_policy
from verita_gateway.policy import policy_from_dict
from verita_gateway.replay import cases_from_evidence, replay


def candidate(**edits: object) -> object:
    doc = yaml.safe_load((POLICIES / "fintech" / "refund_payment.yaml").read_text())
    doc["version"] = "2.0-candidate"
    for clause in doc["clauses"]:
        if clause["id"] in edits:
            clause["when"] = edits[clause["id"]]
    return compile_policy(policy_from_dict(doc))


def history(g) -> None:  # type: ignore[no-untyped-def]
    for amount, refunds, standing, channel in [(300, 0, "good", "whatsapp"), (1500, 0, "good", "widget"),
                                               (2000, 0, "good", "whatsapp"), (800, 1, "good", "widget"),
                                               (400, 0, "delinquent", "whatsapp")]:
        c = copy.deepcopy(GOOD)
        c["profile"]["standing"] = standing
        c["history"].update({"refunds_30d": refunds, "payment_amount": 5000})
        g.decide(DecisionRequest(tenant_id="t1", action="refund_payment", channel=channel,
                                 args={"payment_id": f"pay_1{amount}", "amount": amount}, context=c))


def test_unchanged_policy_reproduces_every_decision() -> None:
    g, ev, _ = make_gateway()
    history(g)
    cases, erased = cases_from_evidence(ev.records("t1"), ev.payloads("t1"), "refund_payment")
    report = replay(candidate(), cases, skipped_erased=erased)
    assert report.total == 5 and report.changed == [] and erased == 0


def test_raising_the_auto_limit_shows_flips_and_exposure() -> None:
    g, ev, _ = make_gateway()
    history(g)
    cases, _ = cases_from_evidence(ev.records("t1"), ev.payloads("t1"), "refund_payment")
    report = replay(candidate(**{"RF-4": "args.amount <= 2500 && history.refunds_30d == 0"}), cases,
                    segment_by=["profile.standing"])
    assert report.looser == 2 and report.stricter == 0
    assert report.newly_automatic_count == 2 and report.newly_automatic_amount == 3500.0
    flipped = sorted(r.case.args["amount"] for r in report.changed)
    assert flipped == [1500, 2000]
    assert report.segments["channel"]["widget"]["looser"] == 1
    assert report.segments["profile.standing"]["delinquent"]["same"] == 1  # standing rule still holds
    assert "2 would newly run without a human, total 3,500.00" in report.summary()


def test_trust_floor_still_applies_on_replay() -> None:
    g, ev, _ = make_gateway()
    req = DecisionRequest(tenant_id="t1", action="refund_payment", args={"payment_id": "p", "amount": 300},
                          context=copy.deepcopy(GOOD), trust_floor=Tier.STEP_UP, trust_signals=["request_burst"])
    g.decide(req)
    cases, _ = cases_from_evidence(ev.records("t1"), ev.payloads("t1"), "refund_payment")
    report = replay(candidate(), cases)
    assert report.rows[0].new_tier == Tier.STEP_UP and report.newly_automatic_count == 0


def test_erased_payloads_are_counted_not_replayed() -> None:
    g, ev, _ = make_gateway()
    history(g)
    first_decision = next(r.seq for r in ev.records("t1") if r.kind == "decision")
    ev.erase_payload("t1", first_decision)
    cases, erased = cases_from_evidence(ev.records("t1"), ev.payloads("t1"), "refund_payment")
    report = replay(candidate(), cases, skipped_erased=erased)
    assert report.total == 4 and erased == 1 and "1 skipped" in report.summary()


def test_cli_replay(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    import json

    from verita_gateway.cli import main

    g, ev, _ = make_gateway()
    history(g)
    (tmp_path / "ev.jsonl").write_text("\n".join(r.model_dump_json() for r in ev.records("t1")))
    (tmp_path / "p.jsonl").write_text("\n".join(json.dumps({"seq": k, "payload": v})
                                                for k, v in ev.payloads("t1").items()))
    doc = yaml.safe_load((POLICIES / "fintech" / "refund_payment.yaml").read_text())
    next(c for c in doc["clauses"] if c["id"] == "RF-4")["when"] = "args.amount <= 2500 && history.refunds_30d == 0"
    (tmp_path / "cand.yaml").write_text(yaml.safe_dump(doc))
    assert main(["replay", str(tmp_path / "ev.jsonl"), "--payloads", str(tmp_path / "p.jsonl"),
                 "--policy", str(tmp_path / "cand.yaml")]) == 0
    out = capsys.readouterr().out
    assert "2 change (2 looser, 0 stricter)" in out and "pay_1" not in out

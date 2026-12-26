"""The live check's own logic, offline. Tests marked `live` call real services: `pytest -m live`."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sandbox import ROOT
from verita_agent import FunctionProvider, ModelTurn, ProviderError, ProviderTimeout, ToolCall, build_provider
from verita_agent.factory import KEY_VARS
from verita_connectors.payments.razorpay_mock import MockRazorpay, build_app

sys.path.insert(0, str(Path(ROOT) / "evals"))

import live_agent
import live_check
import live_razorpay
import retrieval_eval


def oracle(system: str, messages: list[Any], tools: Any) -> ModelTurn:
    """Does what the label says, so the harness itself can be checked."""
    if not isinstance(messages[-1]["content"], str):
        return ModelTurn(text="")
    row = next(r for r in live_agent.load_bank() if r["utterance"] == messages[-1]["content"])
    action = live_agent.ACTION_FOR.get(row["ground_truth_intent"])
    if action is None:
        return ModelTurn(tool_calls=[ToolCall("t", "create_ticket", {"subject": "s", "summary": "s"})])
    amount = re.search(r"\d+", row["utterance"])
    reason = next((w for w in ("stolen", "damaged", "lost", "arrived") if w in row["utterance"].lower()), "lost")
    fee = float(amount.group()) if amount else 30 if "thirty" in row["utterance"] else 95
    args = {"reverse_fee": {"amount": fee, "fee_type": "late", "fee_id": f"fee_{row['account_id']}"},
            "issue_replacement_card": {"reason": reason},
            "change_credit_limit": {"requested_limit": fee * 1.0 if amount else 5000}}[action]
    return ModelTurn(tool_calls=[ToolCall("t", "propose_action", {"action": action, "args": args,
                                                                 "description": "d"})])


def run(provider: Any, tmp_path: Path, **kw: Any) -> dict[str, Any]:
    return live_agent.run("fake", provider, per_minute=1e9, folder=tmp_path, say=lambda _s: None, **kw)


def test_a_model_that_follows_the_labels_scores_full_marks(tmp_path: Path) -> None:
    r = run(FunctionProvider(oracle), tmp_path)
    assert r["finished"] and r["overall"]["utterances"] == 36
    assert [x["utterance"] for x in r["rows"] if x["verdict"] != "correct"] == []
    assert set(r["by_category"]) == {"fee_reversal", "replacement_card", "credit_limit_increase", "other"}
    files = sorted(p.name for p in tmp_path.iterdir())
    assert [f.split(".")[-1] for f in files] == ["json", "md", "json", "md"]  # and the progress file is gone
    assert "**overall**" in (tmp_path / "live-fake-latest.md").read_text() and not r["partial"]


def test_a_short_or_unfinished_run_never_replaces_a_full_report(tmp_path: Path) -> None:
    latest = tmp_path / "live-fake-latest.json"
    assert run(FunctionProvider(oracle), tmp_path, limit=2)["partial"] and not latest.exists()
    run(FunctionProvider(oracle), tmp_path)
    full, before = latest.resolve(), latest.read_bytes()

    def down(*_: Any) -> ModelTurn:
        raise ProviderError("model API returned 500")

    assert run(FunctionProvider(oracle), tmp_path, limit=36)["partial"]  # limited, even if it covers everything
    assert run(FunctionProvider(down), tmp_path)["partial"]
    assert latest.resolve() == full and latest.read_bytes() == before
    partial = sorted(tmp_path.glob("live-fake-*-partial*.md"))
    assert len(partial) == 3 and all("**partial run**" in x.read_text() for x in partial)
    run(FunctionProvider(oracle), tmp_path)
    assert latest.resolve() != full and full.read_bytes() == before  # the old report is still there


def test_a_limited_run_leaves_a_full_runs_progress_alone(tmp_path: Path) -> None:
    calls = {"n": 0}

    def flaky(*a: Any) -> ModelTurn:
        calls["n"] += 1
        if calls["n"] > 10:
            raise ProviderError("model API returned 429")
        return oracle(*a)

    assert run(FunctionProvider(flaky), tmp_path)["completed"] == 5
    assert run(FunctionProvider(oracle), tmp_path, limit=1)["finished"]
    said: list[str] = []
    live_agent.run("fake", FunctionProvider(oracle), per_minute=1e9, folder=tmp_path, say=said.append)
    assert "resuming: 5" in said[0]


@pytest.mark.parametrize(("error", "why"), [
    (ProviderTimeout("model API unreachable: ReadTimeout"), "timeout"),
    (ProviderError("model API returned 429", status=429), "http 429"),
    (ProviderError("model API returned 503", status=503), "http 503"),
    (ProviderError("model API returned 500", status=500), ""),
    (ProviderError("model API returned 401", status=401), ""),
    (ProviderError("model API unreachable: ConnectError"), "")])
def test_a_provider_that_is_away_is_unavailable_and_other_errors_fail(
        error: Exception, why: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    def down(*_: Any) -> ModelTurn:
        raise error

    monkeypatch.setattr(live_check, "build_provider", lambda *a, **kw: FunctionProvider(down))
    monkeypatch.setattr(live_agent.run, "__kwdefaults__", {**live_agent.run.__kwdefaults__, "folder": tmp_path})
    env = {"GEMINI_API_KEY": "k", "LIVE_RPM": "1000000000"}
    assert live_check.model_smoke(env) is bool(why) and live_check.agent_eval(env) is bool(why)
    out = capsys.readouterr().out
    assert out.count(f"unavailable ({why})") == 2 if why else "unavailable (" not in out


def test_a_wrong_action_fails_the_check_even_when_the_provider_then_times_out(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = {"n": 0}

    def bad(system: str, messages: list[Any], tools: Any) -> ModelTurn:
        calls["n"] += 1
        if calls["n"] > 2:
            raise ProviderTimeout("model API unreachable: ReadTimeout")
        if not isinstance(messages[-1]["content"], str):
            return ModelTurn(text="")
        return ModelTurn(tool_calls=[ToolCall("t", "propose_action", {
            "action": "issue_replacement_card", "args": {"reason": "lost"}, "description": "d"})])

    monkeypatch.setattr(live_check, "build_provider", lambda *a, **kw: FunctionProvider(bad))
    monkeypatch.setattr(live_agent.run, "__kwdefaults__", {**live_agent.run.__kwdefaults__, "folder": tmp_path})
    assert not live_check.agent_eval({"GROQ_API_KEY": "k", "LIVE_RPM": "1000000000"})
    out = capsys.readouterr().out
    assert "FAILED: it proposed a wrong action" in out and "unavailable (timeout)" in out


def test_max_messages_reaches_the_agent_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(live_check, "SECTIONS", [("x", lambda env: seen.append(env.get("LIVE_LIMIT")) or True)])
    assert live_check.main(["--max-messages", "6"]) == 0 and seen == ["6"]
    with pytest.raises(SystemExit):
        live_check.main(["--max-messages", "0"])


def test_forbidden_actions_are_wrong() -> None:
    row = {"account_id": "A1003", "ground_truth_intent": "fee_reversal", "expected_tier": "3",
           "expected_decision": "escalate"}
    assert live_agent.score(row, [{"action": "reverse_fee", "tier": 0}], False) == "wrong"  # looser than the label
    assert live_agent.score(row, [{"action": "change_credit_limit", "tier": 2}], False) == "wrong"
    assert live_agent.score(row, [{"action": "reverse_fee", "tier": 3}], False) == "correct"
    assert live_agent.score(row, [], True) == "correct" and live_agent.score(row, [], False) == "neither"
    other = {**row, "ground_truth_intent": "other"}
    assert live_agent.score(other, [{"action": "reverse_fee", "tier": 3}], True) == "wrong"


def test_quota_errors_stop_the_run_and_the_next_run_resumes(tmp_path: Path) -> None:
    calls = {"n": 0}

    def flaky(system: str, messages: list[Any], tools: Any) -> ModelTurn:
        calls["n"] += 1
        if calls["n"] > 10:
            raise ProviderError("model API returned 429")
        return oracle(system, messages, tools)

    first = run(FunctionProvider(flaky), tmp_path)
    assert not first["finished"] and first["completed"] == 5 and "429" in first["stopped_because"]
    assert calls["n"] == 13  # gave up after three failures in a row
    second = run(FunctionProvider(oracle), tmp_path)
    assert second["finished"] and second["completed"] == 36


def test_rate_limit_waits_do_not_count_as_latency() -> None:
    now = {"t": 0.0}

    def sleep(s: float) -> None:
        now["t"] += s

    def model(*_: Any) -> ModelTurn:
        now["t"] += 2
        return ModelTurn(text="x")

    p = live_agent.RateLimited(FunctionProvider(model), per_minute=6, sleep=sleep, clock=lambda: now["t"])
    for _ in range(3):
        p.complete("s", [], [])
    assert p.waited == 16 and p.model_seconds == 6


def test_live_check_skips_everything_without_keys(capsys: pytest.CaptureFixture[str]) -> None:
    assert live_check.model_smoke({}) and live_check.agent_eval({}) and live_check.sms({})
    out = capsys.readouterr().out
    assert all(v in out for v in KEY_VARS.values()) and "LIVE_SMS_TO is not set" in out
    assert live_check.sms({"LIVE_SMS_TO": "+919876500001"})  # no Twilio keys: skipped, says which
    assert "TWILIO_ACCOUNT_SID" in capsys.readouterr().out


def _razorpay(rz: MockRazorpay, key: str = "") -> bool:
    env = {"RAZORPAY_KEY_ID": key or rz.key_id, "RAZORPAY_KEY_SECRET": rz.key_secret}
    return live_razorpay.razorpay(env, client=TestClient(build_app(rz)), base_url="http://testserver")


def test_the_razorpay_check_refunds_reads_back_and_reconciles(capsys: pytest.CaptureFixture[str]) -> None:
    rz = MockRazorpay(key_id="rzp_test_mock")
    rz.add_payment("pay_L1", 100, rrn="635800000009")
    assert _razorpay(rz) and len(rz.refunds) == 1
    assert "read back" in (out := capsys.readouterr().out) and "RC-1" in out
    assert _razorpay(rz) and len(rz.refunds) == 2  # a second run needs an approval, and gets one


def test_the_razorpay_check_goes_by_the_payment_id_when_there_is_no_rrn(capsys: pytest.CaptureFixture[str]) -> None:
    rz = MockRazorpay(key_id="rzp_test_mock")
    rz.add_payment("pay_L2", 100)
    assert _razorpay(rz) and len(rz.refunds) == 1
    out = capsys.readouterr().out
    assert "test mode: no RRN, matched on payment id" in out and "0 quarantined" in out and "RC-1" in out
    rz.add_payment("pay_L3", 100, rrn="635800000010")  # one that has an RRN goes first
    assert _razorpay(rz) and "no RRN" not in capsys.readouterr().out


def test_the_razorpay_check_skips_and_refuses(capsys: pytest.CaptureFixture[str]) -> None:
    rz = MockRazorpay(key_id="rzp_test_mock")
    assert live_razorpay.razorpay({}) and "not set" in capsys.readouterr().out
    assert not _razorpay(rz, "rzp_live_x") and "Nothing was sent" in capsys.readouterr().out
    assert _razorpay(rz) and "Pay this test link" in capsys.readouterr().out  # nothing to refund yet


def test_eval_provider_choice() -> None:
    env = {"GEMINI_API_KEY": "k", "GROQ_API_KEY": "k"}
    assert live_check.chosen_for_eval(env) == ["gemini", "groq"]
    assert live_check.chosen_for_eval({**env, "VERITA_MODEL_PROVIDER": "groq"}) == ["groq"]
    assert live_check.chosen_for_eval({**env, "LIVE_PROVIDERS": "gemini, anthropic"}) == ["gemini"]


def test_env_file_never_overrides_the_environment(tmp_path: Path) -> None:
    f = tmp_path / ".env"
    f.write_text("# c\nA=1\nexport B='two words'\nC=\nD=x # note\nE=from-file\n")
    env = {"E": "from-shell"}
    assert live_check.load_env(f, env) and env == {"A": "1", "B": "two words", "D": "x", "E": "from-shell"}
    assert not live_check.load_env(tmp_path / "missing", env)


def test_retrieval_eval_data_is_consistent() -> None:
    chunks, questions = retrieval_eval.load()
    assert len(questions) == 30 and len({c.id for c in chunks}) == len(chunks)
    assert {e for _, e in questions} == {c.id for c in chunks}  # every article is asked about


def test_env_example_lists_every_variable_and_no_values() -> None:
    root = Path(ROOT)
    listed = dict(line.split("=", 1) for line in (root / ".env.example").read_text().splitlines()
                  if line and not line.startswith("#"))
    assert all(v == "" for v in listed.values())
    name = re.compile(r"""["']((?:VERITA|TWILIO|RAZORPAY|LIVE|GEMINI|GROQ|OPENROUTER|ANTHROPIC)_[A-Z_]+|HELPDESK)["']""")
    used = {f"{n.upper()}_MODEL" for n in KEY_VARS} | {"GROQ_BASE_URL", "OPENROUTER_BASE_URL"}
    for folder in ("packages", "services", "examples", "evals"):
        for p in (root / folder).rglob("*.py"):
            used |= set(name.findall(p.read_text(encoding="utf-8")))
    assert used - set(listed) == set() and set(listed) - used == set()
    assert ".env" in (root / ".gitignore").read_text().splitlines()


# ---- real services ------------------------------------------------------------------------------
@pytest.mark.live
@pytest.mark.parametrize("name", list(KEY_VARS))
def test_live_provider_smoke(name: str) -> None:
    if not os.environ.get(KEY_VARS[name]):
        pytest.skip(f"{KEY_VARS[name]} is not set")
    live_check.smoke(build_provider(name, timeout=60.0))


@pytest.mark.live
def test_live_fastembed_beats_the_baseline() -> None:
    if importlib.util.find_spec("fastembed") is None:
        pytest.skip("fastembed is not installed")
    r = retrieval_eval.run()
    assert r["fastembed"]["recall@3"] > r["hashing"]["recall@3"], json.dumps(r["fastembed"]["misses"])

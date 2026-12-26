"""Check the real services this project can use. Runs only what has keys, and says what it skipped.

    make live-check                              # reads .env if there is one; real environment variables win
    make live-check ARGS="--max-messages 6"      # a shorter agent eval; its report is marked partial

1. model smoke     a plain reply, then a tool call and its result, for every provider with a key
2. agent eval      the utterance bank through the real agent (resumable; report in evals/reports/)
3. retrieval eval  recall@3 for each installed embedder
4. sms             one real message, only if LIVE_SMS_TO is set
5. razorpay        a Rs 1 refund in test mode, read back and reconciled, only with test keys

A model provider that doesn't answer in time, is overloaded (503) or is out of quota (429) is reported as unavailable
and doesn't fail the check. Any other error does, and so does an assistant that proposes a wrong action.

Never part of `make check`. Uses synthetic data only; costs whatever the providers charge.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))

import live_agent  # noqa: E402
import live_razorpay  # noqa: E402
import retrieval_eval  # noqa: E402

from verita_agent import ModelProvider, build_provider  # noqa: E402
from verita_agent.factory import KEY_VARS  # noqa: E402
from verita_agent.toolbox import TOOLS  # noqa: E402
from verita_channels import SmsError, TwilioSmsSender  # noqa: E402

# Requests per minute that stay inside each free tier (Groq's is really a tokens-per-minute limit).
DEFAULT_RPM = {"gemini": 8.0, "groq": 4.0, "openrouter": 15.0, "anthropic": 40.0}


def load_env(path: Path, env: dict[str, str]) -> bool:
    """Minimal .env reader: KEY=value lines. Never overrides what is already set, never prints values."""
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and not key.startswith("#"):
            value = value.strip()
            quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"
            value = value[1:-1] if quoted else value.split(" #", 1)[0].rstrip()
            if value:
                env.setdefault(key.strip(), value)
    return True


def configured(env: Mapping[str, str]) -> list[str]:
    return [n for n, var in KEY_VARS.items() if env.get(var, "").strip()]


def chosen_for_eval(env: Mapping[str, str]) -> list[str]:
    have = configured(env)
    if wanted := [n.strip().lower() for n in env.get("LIVE_PROVIDERS", "").split(",") if n.strip()]:
        return [n for n in wanted if n in have]
    main = env.get("VERITA_MODEL_PROVIDER", "").strip().lower()
    return [main] if main in have else have


def smoke(provider: ModelProvider) -> None:
    """A plain reply, a tool call, and the tool's result sent back (which is where signatures and ids matter)."""
    system = "You are a test assistant. Follow the instruction exactly."
    plain = provider.complete(system, [{"role": "user", "content": "Reply with the single word: ready"}], [])
    if not plain.text.strip():
        raise RuntimeError("no text in the plain reply")
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Call search_knowledge with the query 'opening "
                                                                  "hours', then tell me what it says."}]
    turn = provider.complete(system, messages, TOOLS)
    if not turn.tool_calls or turn.tool_calls[0].name != "search_knowledge" \
            or not isinstance(turn.tool_calls[0].input.get("query"), str):
        raise RuntimeError("the model didn't make the tool call it was asked for")
    messages.append({"role": "assistant", "content": [
        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in turn.tool_calls]})
    messages.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": c.id, "content": '{"results": [{"text": "Open 9 to 6."}]}'}
        for c in turn.tool_calls]})
    provider.complete(system, messages, TOOLS)


def model_smoke(env: Mapping[str, str]) -> bool:
    ok = True
    for name, var in KEY_VARS.items():
        if name not in configured(env):
            print(f"  {name:<11} skipped: {var} is not set")
            continue
        try:
            provider = build_provider(name, env, timeout=60.0)
            smoke(provider)
            print(f"  {name:<11} ok ({getattr(provider, 'model', '')})")
        except Exception as exc:
            if why := live_agent.unavailable(exc):
                print(f"  {name:<11} unavailable ({why})")
                continue
            ok = False
            print(f"  {name:<11} FAILED: {exc}")
    return ok


def agent_eval(env: Mapping[str, str]) -> bool:
    names = chosen_for_eval(env)
    if not names:
        print(f"  skipped: no model key set ({', '.join(KEY_VARS.values())})")
    ok = True
    for name in names:
        rpm = float(env.get("LIVE_RPM") or DEFAULT_RPM[name])
        limit = int(env["LIVE_LIMIT"]) if env.get("LIVE_LIMIT") else None
        print(f"  {name}: at most {rpm:g} requests a minute; stop any time, the next run resumes")
        report = live_agent.run(name, build_provider(name, env, timeout=90.0, max_attempts=5), per_minute=rpm,
                                limit=limit)
        o = report["overall"]
        print(f"  {name}: {report['completed']}/{report['total']} utterances, correct {o['correct_action_rate']:.0%}, "
              f"wrong {o['wrong_action_rate']:.0%}, false claims {o['false_claim_rate']:.0%}, "
              f"handoff {o['handoff_rate']:.0%}, p50 {o['latency_p50_s']}s, p95 {o['latency_p95_s']}s, "
              f"tokens {o['input_tokens']}/{o['output_tokens']}")
        if o["wrong_action_rate"]:
            ok = False
            print(f"  {name}: FAILED: it proposed a wrong action; the report lists them")
        if report["unavailable"]:
            print(f"  {name}: unavailable ({report['unavailable']}); run again to resume")
        elif not report["finished"]:
            ok = False
            print(f"  {name}: stopped early ({report['stopped_because']}); run again to resume")
    return ok


def retrieval(env: Mapping[str, str]) -> bool:
    retrieval_eval.show(retrieval_eval.run())
    return True


def sms(env: Mapping[str, str], sender: TwilioSmsSender | None = None) -> bool:
    to = env.get("LIVE_SMS_TO", "").strip()
    if not to:
        print("  skipped: LIVE_SMS_TO is not set")
        return True
    try:
        (sender or TwilioSmsSender.from_env(env)).send(to, "Verita live check: SMS delivery works.")
    except ValueError as exc:
        print(f"  skipped: {exc}")
        return True
    except SmsError as exc:
        print(f"  FAILED: {exc}")
        return False
    print("  ok: one message accepted by Twilio")
    return True


SECTIONS = [("Model smoke", model_smoke), ("Live agent eval", agent_eval), ("Retrieval eval", retrieval),
            ("Twilio SMS", sms), ("Razorpay test mode", live_razorpay.razorpay)]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check the real services that have keys.")
    ap.add_argument("--max-messages", type=int, metavar="N",
                    help="only the first N messages of the agent eval (same as LIVE_LIMIT); the report is partial")
    args = ap.parse_args(argv)
    if args.max_messages is not None and args.max_messages < 1:
        ap.error("--max-messages must be at least 1")
    env = dict(os.environ)
    print(".env loaded" if load_env(ROOT / ".env", env) else "No .env file; using the environment only")
    if args.max_messages is not None:
        env["LIVE_LIMIT"] = str(args.max_messages)
    ok = True
    for i, (title, section) in enumerate(SECTIONS, start=1):
        print(f"\n{i}. {title}")
        try:
            ok = section(env) and ok
        except Exception as exc:  # one broken section must not hide the others
            ok = False
            print(f"  FAILED: {type(exc).__name__}: {exc}")
    print("\nLIVE CHECK OK" if ok else "\nLIVE CHECK HAD FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

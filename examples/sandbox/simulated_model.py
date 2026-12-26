"""A deterministic stand-in for an LLM, so demos and channel tests run with no API key."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from verita_agent import ModelTurn, ToolCall, ToolSpec
from verita_agent.provider import Message


def _last_user_text(messages: list[Message]) -> str:
    for m in reversed(messages):
        if m["role"] == "user" and isinstance(m["content"], str):
            return m["content"]
    return ""


def _tool_results_since_user(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in reversed(messages):
        if m["role"] == "user" and isinstance(m["content"], str):
            break
        if m["role"] == "user":
            out += [json.loads(b["content"]) for b in m["content"] if b.get("type") == "tool_result"]
    return out


class SimulatedModel:
    """A deterministic stand-in for an LLM: enough judgement to drive the demo."""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        text = _last_user_text(messages).lower()
        results = _tool_results_since_user(messages)
        self.n += 1

        def use(name: str, **args: Any) -> ModelTurn:
            return ModelTurn(tool_calls=[ToolCall(id=f"sim{self.n}", name=name, input=args)])

        if "how long" in text or "how many days" in text:
            if not results:
                return use("search_knowledge", query=text)
            hit = results[-1]["results"][0]
            return ModelTurn(text=f"{hit['text']} [{hit['id']}]")

        failed = re.search(r"\butr|payment (has )?failed|failed payment|never arrived|\b\d{12}\b", text)
        if failed and "emi" not in text:
            if results:
                return ModelTurn(text="")
            ref = re.search(r"\b(utr\d{4,5}|\d{12})\b", text)
            return use("report_failed_payment", **({"utr": ref.group(1)} if ref else {}))

        if "charged twice" in text or "refund" in text:
            if not results:
                return use("get_customer")
            if len(results) == 1:
                payments = results[0]["records"]
                dup = next((p for p in payments if "twice" in p.get("note", "")), None)
                fee = next((p for p in payments if "fee" in p.get("note", "")), None)
                pre = next((p for p in payments if "prepayment" in p.get("note", "")), None)
                target = fee if "fee" in text else pre if "prepayment" in text else dup
                if target is None:
                    return ModelTurn(text="Which payment is this about?")
                amount = float(m.group(1)) if (m := re.search(r"(\d{3,6})", text)) else target["amount"]
                return use("propose_action", action="refund_payment",
                           args={"payment_id": target["payment_id"], "amount": amount},
                           description=f"refund {amount:.0f} on {target['payment_id']}")
            return ModelTurn(text="")

        if "person" in text or "human" in text or "ridiculous" in text:
            if not results:
                return use("create_ticket", subject="Duplicate EMI debit, customer wants a person",
                           summary="Customer was debited twice for one EMI and is frustrated; refund is waiting "
                                   "on verification.",
                           requests=["refund the duplicate EMI debit", "speak to a person"],
                           urgency=0.6, impact=0.5, frustration=0.9, flags=["money_at_risk"],
                           suggested_next_step="Confirm the duplicate debit and complete the refund.")
            return ModelTurn(text="")
        return ModelTurn(text="I can help with payments, refunds and your loan. What do you need?")

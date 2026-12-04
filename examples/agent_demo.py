"""Agent demo: a customer conversation end to end, with no API keys.

    make agent-demo                 # built-in ticket store
    make agent-demo HELPDESK=freshdesk   # tickets go to the local mock Freshdesk

The "model" here is a small rule-based stand-in (SimulatedModel) so the demo runs offline.
Swap in AnthropicProvider(api_key=...) to use a real model; nothing else changes.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from typing import Any

from fastapi.testclient import TestClient

from sandbox import TENANT, build_world
from verita_agent import ModelTurn, Session, ToolCall, ToolSpec
from verita_agent.provider import FunctionProvider, Message
from verita_connectors.helpdesk import FreshdeskAdapter, HelpdeskAdapter
from verita_connectors.helpdesk.freshdesk_mock import MockFreshdesk, build_app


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

        if "charged twice" in text or "refund" in text:
            if not results:
                return use("get_customer")
            if len(results) == 1:
                payments = results[0]["records"]
                dup = next((p for p in payments if "twice" in p.get("note", "")), None)
                fee = next((p for p in payments if "fee" in p.get("note", "")), None)
                target = fee if "fee" in text else dup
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


def build_helpdesk() -> tuple[HelpdeskAdapter, MockFreshdesk | None]:
    if os.environ.get("HELPDESK") == "freshdesk":
        state = MockFreshdesk(api_key="demo-key")
        return FreshdeskAdapter("http://testserver", "demo-key", client=TestClient(build_app(state))), state
    return build_world(FunctionProvider(SimulatedModel())).helpdesk, None


def main() -> int:
    desk, fd_state = build_helpdesk()
    w = build_world(FunctionProvider(SimulatedModel()), helpdesk=desk)
    s = Session(tenant_id=TENANT, customer_id="cust_asha", channel="widget")
    print(f"Helpdesk: {desk.name}\n")

    def turn(text: str) -> Any:
        print(f"Customer: {text}")
        r = w.runtime.handle(s, text)
        print(f"Verita:   {r.text}")
        if r.citations:
            print(f"          sources: {', '.join(c['source'] for c in r.citations)}")
        for d in r.decisions:
            print(f"          [{d['action']} -> tier {d['tier']}, {d['state']}]")
        if r.ticket:
            print(f"          [ticket {r.ticket.get('ticket_id')} {r.ticket.get('priority', '')} "
                  f"{'; '.join(r.ticket.get('reasons', []))}]")
        print()
        return r

    turn("hi")
    turn("how long does a refund take?")
    turn("please refund the late fee")
    r = turn("I was charged twice for my EMI, refund the duplicate 1500")
    turn("this is ridiculous, I want a person")

    rid = r.pending[0]
    print("(Asha enters the OTP; the host app's OTP service confirms it)")
    token = w.gateway.confirm_step_up(TENANT, rid, method="sms_otp")
    done = w.runtime.resume(s, rid, token)
    print(f"Verita:   {done.text}\n")

    print("Payment provider refunds:", [f"{x['refund_id']} Rs {x['amount']:.0f} on {x['payment_id']}"
                                        for x in w.payments.refunds])
    ticket = w.helpdesk.get_ticket(s.ticket_id or "")
    print(f"\nTicket {ticket.id} (P{int(ticket.priority)}, {ticket.status.value}) for {ticket.requester_email}:")
    print("  " + ticket.description.replace("<br>", "\n").replace("\n", "\n  "))
    if fd_state is not None:
        raw = fd_state.tickets[int(ticket.id)]
        print(f"\nFreshdesk wire format: priority={raw['priority']} status={raw['status']} tags={raw['tags']}")
    kinds = [r.kind for r in w.evidence.records(TENANT)]
    print(f"\nEvidence chain: {len(kinds)} records: {', '.join(kinds)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

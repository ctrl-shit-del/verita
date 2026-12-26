"""Agent demo: a customer conversation end to end, with no API keys.

    make agent-demo                 # built-in ticket store
    make agent-demo HELPDESK=freshdesk   # tickets go to the local mock Freshdesk

The "model" here is a small rule-based stand-in (SimulatedModel) so the demo runs offline.
Set VERITA_MODEL_PROVIDER and its key to use a real model; nothing else changes (a real model may not
propose the same actions, so the scripted ending can differ).
"""

from __future__ import annotations

import os
import sys
from typing import Any

from fastapi.testclient import TestClient

from sandbox import TENANT, build_world, demo_config
from sandbox.simulated_model import SimulatedModel
from verita_agent import FunctionProvider, Session, provider_from_env
from verita_connectors.helpdesk import FreshdeskAdapter, HelpdeskAdapter
from verita_connectors.helpdesk.freshdesk_mock import MockFreshdesk, build_app


def build_helpdesk() -> tuple[HelpdeskAdapter, MockFreshdesk | None]:
    if os.environ.get("HELPDESK") == "freshdesk":
        state = MockFreshdesk(api_key="demo-key")
        return FreshdeskAdapter("http://testserver", "demo-key", client=TestClient(build_app(state))), state
    return build_world(FunctionProvider(SimulatedModel())).helpdesk, None


def main() -> int:
    desk, fd_state = build_helpdesk()
    w = build_world(provider_from_env(simulated=FunctionProvider(SimulatedModel())), helpdesk=desk,
                    **demo_config("agent-demo"))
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

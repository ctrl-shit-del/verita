"""The same refund asked for again, on the same or any other channel, pays once."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from sandbox import TENANT
from sandbox.stack import WIDGET_SECRET, Stack, build_stack
from verita_channels import issue_widget_token
from verita_gateway import DecisionOutcome, DecisionRequest, PolicyRegistry, RequestState

PHONE, EMAIL = "919876500001", "asha@example.com"
SMALL, LARGE = "please refund the late fee", "I was charged twice, please refund"  # runs at once; needs a code
POLICIES = Path(__file__).resolve().parents[3] / "policies"


def whatsapp(s: Stack, text: str) -> str:
    body, sig = s.whatsapp.inbound(PHONE, text=text)
    s.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})
    return s.whatsapp.texts_to(PHONE)[-1]


def widget(s: Stack, text: str) -> str:
    token = issue_widget_token(TENANT, "cust_asha", WIDGET_SECRET)
    r = s.client.post("/v1/widget/messages", json={"text": text}, headers={"Authorization": f"Bearer {token}"})
    return str(r.json()["messages"][-1]["text"])


def email(s: Stack, text: str) -> str:
    s.email(EMAIL, text)
    return s.mail.to(EMAIL)[-1].text


CHANNELS: dict[str, Callable[[Stack, str], str]] = {"whatsapp": whatsapp, "widget": widget, "email": email}
PAIRS = [(a, b) for a in CHANNELS for b in CHANNELS]


def lose_the_answer(s: Stack, first: str) -> None:
    """The refund is made on `first`, but the provider's answer never arrives and the history doesn't show it."""
    conn: Any = s.world.toolbox.connectors["refund_payment"]
    real = conn.execute

    def lost(action: str, args: dict[str, Any], key: str) -> None:
        real(action, args, key)
        raise TimeoutError

    conn.execute = lost
    CHANNELS[first](s, SMALL)
    conn.execute = real
    for c in s.world.directory.data.values():
        c["refunds_30d"] = 0  # otherwise the policy would already ask for a code


def refunds(s: Stack) -> int:
    return len(s.world.razorpay.refunds)


@pytest.mark.parametrize(("first", "again"), PAIRS)
def test_asked_again_while_the_first_outcome_is_unknown(first: str, again: str) -> None:
    s = build_stack(assistant_money=True)
    lose_the_answer(s, first)
    [open_request] = s.world.gateway.list_requests(TENANT, {RequestState.NEEDS_RECONCILIATION})
    told = CHANNELS[again](s, SMALL)
    assert "already an open request" in told and "initiated" not in told
    assert refunds(s) == 1 and not s.sms.sent
    held = [r for r in s.world.gateway.list_requests(TENANT) if r.request.action == "refund_payment"]
    assert [r.request.request_id for r in held] == [open_request.request.request_id]


@pytest.mark.parametrize(("first", "again"), PAIRS)
def test_asked_again_while_the_first_waits_for_a_code(first: str, again: str) -> None:
    s = build_stack(assistant_money=True)
    CHANNELS[first](s, LARGE)
    CHANNELS[again](s, LARGE)
    held = s.world.gateway.list_requests(TENANT, {RequestState.AWAITING_STEP_UP})
    assert len(held) == 1 and refunds(s) == 0
    CHANNELS[first](s, s.sms.last_code(PHONE))
    assert refunds(s) == 1


@pytest.mark.parametrize(("first", "again"), PAIRS)
def test_asked_again_after_the_first_was_paid(first: str, again: str) -> None:
    """The target is free by then, but nothing is left to refund, so it goes to the team."""
    s = build_stack(assistant_money=True)
    CHANNELS[first](s, SMALL)
    assert refunds(s) == 1
    assert "to our team" in CHANNELS[again](s, SMALL)
    assert refunds(s) == 1 and not s.sms.sent


@pytest.mark.parametrize(("first", "again"), PAIRS)
def test_a_second_part_of_the_same_payment_needs_a_person(first: str, again: str) -> None:
    s = build_stack(assistant_money=True)
    CHANNELS[first](s, "please refund 200 of the late fee")
    told = CHANNELS[again](s, "please refund 200 of the late fee")
    assert refunds(s) == 1 and "initiated" not in told
    [waiting] = s.world.gateway.list_requests(TENANT, {RequestState.AWAITING_APPROVAL})
    assert waiting.decision.matched_clause == "RF-8"


@pytest.mark.parametrize("first", CHANNELS)
def test_asked_again_through_the_api(first: str) -> None:
    s = build_stack(assistant_money=True)
    lose_the_answer(s, first)
    [held] = s.world.gateway.list_requests(TENANT, {RequestState.NEEDS_RECONCILIATION})

    def ask(payment_id: str) -> DecisionOutcome:
        return s.world.gateway.decide(DecisionRequest(
            tenant_id=TENANT, action="refund_payment", channel="api", subject=held.request.subject,
            context=held.request.context, args={**held.request.args, "payment_id": payment_id}))

    same = ask(held.request.args["payment_id"])
    assert same.repeat and same.token is None and same.decision.request_id == held.request.request_id
    respelled = ask(f" {held.request.args['payment_id'].upper()}")  # the same payment to a person reading it
    assert respelled.repeat and respelled.token is None


def test_every_money_policy_names_its_target() -> None:
    for pack in ("fintech", "disputes", "core", "cards"):
        registry = PolicyRegistry.from_directory(POLICIES / pack)
        for action in registry.actions():
            assert action.exclusive_on or not action.moves_money, action.name

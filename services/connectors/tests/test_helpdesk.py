from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from verita_connectors.helpdesk import (
    BuiltinHelpdesk,
    FreshdeskAdapter,
    HelpdeskConnector,
    HelpdeskError,
    HelpdeskOutcomeUnknown,
    Priority,
    TicketBrief,
    TicketStatus,
    dedupe_tag,
)
from verita_connectors.helpdesk.freshdesk_mock import MockFreshdesk, build_app
from verita_connectors.helpdesk.webhooks import TicketEvent, build_router
from verita_gateway import (
    DecisionRequest,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)

ROOT = Path(__file__).resolve().parents[3]


def brief(**kw: Any) -> TicketBrief:
    base: dict[str, Any] = {"requester_email": "asha@example.com", "requester_name": "Asha", "subject": "Charged twice",
                            "summary": "Customer was charged twice for one payment.", "priority": Priority.P2,
                            "priority_reasons": ["money at risk"], "tags": ["verita"], "dedupe_key": "req_1"}
    base.update(kw)
    return TicketBrief(**base)


def freshdesk() -> tuple[FreshdeskAdapter, MockFreshdesk, list[float]]:
    state = MockFreshdesk(api_key="k")
    sleeps: list[float] = []
    adapter = FreshdeskAdapter("http://testserver", "k", client=TestClient(build_app(state)), sleep=sleeps.append)
    return adapter, state, sleeps


@pytest.fixture(params=["builtin", "freshdesk"])
def adapter(request: pytest.FixtureRequest) -> Any:
    return BuiltinHelpdesk() if request.param == "builtin" else freshdesk()[0]


# ---- contract: every adapter behaves the same ----------------------------------------
def test_create_get_and_priority_round_trip(adapter: Any) -> None:
    t = adapter.create_ticket(brief(priority=Priority.P1))
    got = adapter.get_ticket(t.id)
    assert got.priority == Priority.P1 and got.status == TicketStatus.OPEN and got.subject == "Charged twice"


def test_same_dedupe_key_never_creates_two_tickets(adapter: Any) -> None:
    a = adapter.create_ticket(brief())
    b = adapter.create_ticket(brief())
    assert a.id == b.id
    assert len(adapter.open_tickets_for("asha@example.com")) == 1


def test_open_tickets_excludes_resolved(adapter: Any) -> None:
    a = adapter.create_ticket(brief(dedupe_key="r1"))
    adapter.create_ticket(brief(dedupe_key="r2"))
    adapter.update_ticket(a.id, status=TicketStatus.RESOLVED)
    assert [t.id for t in adapter.open_tickets_for("asha@example.com")] != [a.id]
    assert len(adapter.open_tickets_for("asha@example.com")) == 1


def test_notes(adapter: Any) -> None:
    t = adapter.create_ticket(brief())
    adapter.add_note(t.id, "Customer verified by OTP.")


# ---- Freshdesk specifics -----------------------------------------------------------------
def test_freshdesk_wire_format() -> None:
    a, state, _ = freshdesk()
    t = a.create_ticket(brief(priority=Priority.P1))
    raw = state.tickets[int(t.id)]
    assert raw["priority"] == 4 and raw["status"] == 2 and raw["source"] == 7  # urgent, open, chat
    assert dedupe_tag("req_1") in raw["tags"] and "Summary:" in raw["description"]
    a.add_note(t.id, "verified")
    assert state.notes[int(t.id)][0]["private"] is True


def test_freshdesk_rate_limit_is_retried_after_wait() -> None:
    a, state, sleeps = freshdesk()
    state.fail_next = ["429"]
    a.open_tickets_for("x@example.com")
    assert sleeps == [1.0]


def test_freshdesk_dropped_response_after_create_does_not_duplicate() -> None:
    a, state, _ = freshdesk()
    state.fail_next = ["drop_after_create"]
    t = a.create_ticket(brief())
    assert len(state.tickets) == 1 and t.id == "1"


def test_freshdesk_persistent_server_errors_raise() -> None:
    a, state, _ = freshdesk()
    state.fail_next = ["500", "500", "500"]
    with pytest.raises(HelpdeskOutcomeUnknown, match="after 3 attempts"):
        a.update_ticket("1", status=TicketStatus.PENDING)


def test_freshdesk_bad_key() -> None:
    state = MockFreshdesk(api_key="right")
    a = FreshdeskAdapter("http://testserver", "wrong", client=TestClient(build_app(state)))
    with pytest.raises(HelpdeskError, match="401"):
        a.get_ticket("1")


# ---- ticket writes go through the gateway ----------------------------------------------
def test_ticket_creation_is_a_governed_write() -> None:
    reg = PolicyRegistry.from_directory(ROOT / "policies" / "core")
    signer, ev, desk = TokenSigner(), InMemoryEvidenceStore(), BuiltinHelpdesk()
    conn = HelpdeskConnector(desk)
    gw = Gateway(registries={"t": reg}, store=InMemoryRequestStore(), evidence=ev, signer=signer,
                 verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()),
                 connectors=dict.fromkeys(HelpdeskConnector.ACTIONS, conn))
    out = gw.decide(DecisionRequest(tenant_id="t", action="create_ticket",
                                    args={"brief": brief().model_dump(mode="json")}))
    assert out.token
    result = gw.execute("t", out.decision.request_id, token=out.token, idempotency_key=out.decision.request_id)
    assert result.ok and result.reference == "VT-1001"
    assert [r.kind for r in ev.records("t")] == ["decision", "execution"]


def test_note_on_someone_elses_ticket_escalates() -> None:
    reg = PolicyRegistry.from_directory(ROOT / "policies" / "core")
    compiled = reg.get("add_ticket_note")
    assert compiled is not None
    assert compiled.evaluate({"ticket_id": "1", "body": "x"}, {"ticket": {"owned_by_customer": False}}).tier == 3
    assert compiled.evaluate({"ticket_id": "1", "body": "x"}, {}).tier == 3
    assert compiled.evaluate({"ticket_id": "1", "body": "x"}, {"ticket": {"owned_by_customer": True}}).tier == 0


# ---- webhooks --------------------------------------------------------------------------
def test_webhook_secret() -> None:
    got: list[tuple[str, TicketEvent]] = []
    app = FastAPI()
    app.include_router(build_router("s3cret", lambda t, e: got.append((t, e)), tenant_id="acme"))
    c = TestClient(app)
    body = {"ticket_id": "12", "event": "agent_replied", "status": 3}
    assert c.post("/v1/webhooks/helpdesk", json=body).status_code == 401
    assert c.post("/v1/webhooks/helpdesk", json=body, headers={"X-Verita-Secret": "nope"}).status_code == 401
    assert c.post("/v1/webhooks/helpdesk", json=body, headers={"X-Verita-Secret": "s3cret"}).status_code == 200
    assert got[0][0] == "acme" and got[0][1].event == "agent_replied"

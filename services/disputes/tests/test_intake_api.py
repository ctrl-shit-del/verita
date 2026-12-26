"""POST /v1/cases with the assistant's own key."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from sandbox import SANDBOX_REFERENCES, TENANT
from verita_api import ApiKey, Settings, create_app, hash_key
from verita_disputes.chat import failed_payment_tool
from verita_disputes.intake_api import build_cases_router

KEYS = {hash_key("intake"): ApiKey(TENANT, "chat-assistant", frozenset({"intake"})),
        hash_key("agent"): ApiKey(TENANT, "support-bot", frozenset({"agent"})),
        hash_key("elsewhere"): ApiKey("globex", "chat-assistant", frozenset({"intake"}))}
ASK = {"customer_id": "cust_asha", "conversation_id": "c1", "channel": "whatsapp", "utr": "UTR1001"}


@pytest.fixture
def api(world: Any) -> TestClient:
    tools = {TENANT: failed_payment_tool(world.disputes, SANDBOX_REFERENCES)}
    return TestClient(create_app(Settings(gateway=world.gateway, evidence=world.evidence, api_keys=KEYS,
                                          routers=[build_cases_router(KEYS, tools)])))


def post(api: TestClient, key: str = "intake", **change: Any) -> Any:
    return api.post("/v1/cases", headers={"Authorization": f"Bearer {key}"}, json={**ASK, **change})


def test_it_opens_a_case_and_joins_it_from_another_channel(world: Any, api: TestClient) -> None:
    first = post(api).json()
    again = post(api, conversation_id="c2", channel="email").json()
    assert first["case_id"] == again["case_id"] and first["money_returned"] is False
    (case,) = world.disputes.store.cases(TENANT)
    assert [c.channel for c in case.complaints] == ["whatsapp", "email"]
    assert world.gateway.list_requests(TENANT) == [] and world.dispute_ops.reversals == {}  # only reported


def test_someone_elses_payment_looks_like_an_unknown_one(world: Any, api: TestClient) -> None:
    theirs, unknown = post(api, customer_id="cust_vikram").json(), post(api, utr="UTR9999").json()
    assert theirs["status"] == unknown["status"] == "not_found" and world.disputes.store.cases(TENANT) == []


@pytest.mark.parametrize(("key", "change", "code"), [
    ("agent", {}, 403), ("nobody", {}, 401), ("elsewhere", {}, 404), ("intake", {"amount": 5}, 422),
    ("intake", {"rail": "cash"}, 400)])
def test_what_it_refuses(world: Any, api: TestClient, key: str, change: dict[str, Any], code: int) -> None:
    assert post(api, key, **change).status_code == code and world.disputes.store.cases(TENANT) == []

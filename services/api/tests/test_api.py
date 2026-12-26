from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from verita_api import ApiKey, Settings, create_app, hash_key
from verita_gateway import (
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PolicyRegistry,
    TokenSigner,
    TokenVerifier,
)

ROOT = Path(__file__).resolve().parents[3]
CTX = {"profile": {"standing": "good"}, "history": {"refunds_30d": 0, "payment_amount": 20000}}


class AsAsked:
    """Stands in for the tenant's own system: it confirms whatever the request says."""

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        return dict(request.context)


class Bank:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        self.calls += 1
        return ExecutionResult(ok=True, reference=f"rfnd_{self.calls}")


KEYS = {
    "agent-key": ApiKey("acme", "support-bot", frozenset({"agent"})),
    "intake-key": ApiKey("acme", "chat-assistant", frozenset({"intake"})),
    "otp-key": ApiKey("acme", "otp-service", frozenset({"verifier"})),
    "review-key": ApiKey("acme", "maya@acme", frozenset({"reviewer"})),
    "admin-key": ApiKey("acme", "risk@acme", frozenset({"admin"})),
    "other-tenant": ApiKey("globex", "bot", frozenset({"agent"})),
}


@pytest.fixture
def env() -> tuple[TestClient, Bank]:
    reg = PolicyRegistry.from_directory(ROOT / "policies" / "fintech")
    signer, evidence, bank = TokenSigner(), InMemoryEvidenceStore(), Bank()
    gw = Gateway(registries={"acme": reg, "globex": reg}, store=InMemoryRequestStore(), evidence=evidence,
                 signer=signer, verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()),
                 connectors={"refund_payment": bank}, context_provider=AsAsked())
    app = create_app(Settings(gateway=gw, evidence=evidence, api_keys={hash_key(k): v for k, v in KEYS.items()}))
    app.state.gateway, app.state.evidence = gw, evidence
    return TestClient(app), bank


def h(key: str, idem: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}"}
    if idem:
        headers["Idempotency-Key"] = idem
    return headers


def decide(client: TestClient, amount: float, payment: str = "pay_1") -> dict[str, Any]:
    r = client.post("/v1/decisions", headers=h("agent-key"),
                    json={"action": "refund_payment", "args": {"payment_id": payment, "amount": amount},
                          "context": copy.deepcopy(CTX)})
    assert r.status_code == 200, r.text
    return r.json()


def test_auto_tier_end_to_end(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    d = decide(client, 300)
    assert d["tier"] == 0 and d["token"] and d["policy"]["clause"] == "RF-4"
    r = client.post("/v1/executions", headers=h("agent-key", "k1"),
                    json={"request_id": d["request_id"], "token": d["token"]})
    assert r.json()["state"] == "executed" and bank.calls == 1
    again = client.post("/v1/executions", headers=h("agent-key", "k1"),
                        json={"request_id": d["request_id"], "token": d["token"]})
    assert again.status_code == 200 and bank.calls == 1


def test_agent_key_cannot_approve_or_verify(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    d = decide(client, 15000)
    assert d["state"] == "awaiting_approval" and d["token"] is None
    r = client.post(f"/v1/requests/{d['request_id']}/approve", headers=h("agent-key"), json={"reason": "ok"})
    assert r.status_code == 403
    d2 = decide(client, 1500)
    r = client.post(f"/v1/requests/{d2['request_id']}/step-up", headers=h("agent-key"), json={"method": "otp"})
    assert r.status_code == 403


def test_reviewer_approval_flow_records_approver(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    d = decide(client, 15000)
    r = client.post(f"/v1/requests/{d['request_id']}/approve", headers=h("review-key"),
                    json={"reason": "duplicate charge confirmed"})
    token = r.json()["token"]
    dup = client.post(f"/v1/requests/{d['request_id']}/approve", headers=h("review-key"), json={"reason": "again"})
    assert dup.status_code == 409
    client.post("/v1/executions", headers=h("agent-key", "k"), json={"request_id": d["request_id"], "token": token})
    rec = client.get(f"/v1/requests/{d['request_id']}", headers=h("agent-key")).json()
    assert rec["state"] == "executed" and rec["approver"] == "maya@acme" and bank.calls == 1


def test_step_up_flow(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    d = decide(client, 1500)
    assert d["state"] == "awaiting_step_up"
    token = client.post(f"/v1/requests/{d['request_id']}/step-up", headers=h("otp-key"),
                        json={"method": "sms_otp"}).json()["token"]
    r = client.post("/v1/executions", headers=h("agent-key", "k"), json={"request_id": d["request_id"], "token": token})
    assert r.json()["state"] == "executed" and bank.calls == 1


def test_advisory_mode_reports_external_execution(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    d = decide(client, 300)
    r = client.post(f"/v1/executions/{d['request_id']}/result", headers=h("agent-key", "k"),
                    json={"token": d["token"], "ok": True, "reference": "rfnd_ext_9"})
    body = r.json()
    assert body["state"] == "executed" and body["result"]["reference"] == "rfnd_ext_9" and bank.calls == 0


def test_tenants_are_isolated(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    d = decide(client, 300)
    r = client.get(f"/v1/requests/{d['request_id']}", headers=h("other-tenant"))
    assert r.status_code == 404
    r = client.post("/v1/executions", headers=h("other-tenant", "k"), json={"request_id": d["request_id"],
                                                                         "token": d["token"]})
    assert r.status_code == 404


def test_bad_token_is_403(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    a, b = decide(client, 300), decide(client, 300, "pay_2")
    r = client.post("/v1/executions", headers=h("agent-key", "k"), json={"request_id": b["request_id"],
                                                                      "token": a["token"]})
    assert r.status_code == 403


def test_kill_switch_and_evidence(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    assert client.post("/v1/kill-switch", headers=h("agent-key"),
                       json={"action": "refund_payment", "on": True, "reason": "x"}).status_code == 403
    client.post("/v1/kill-switch", headers=h("admin-key"), json={"action": "refund_payment", "on": True,
                                                                 "reason": "incident 42"})
    assert decide(client, 300)["tier"] == 3
    v = client.get("/v1/evidence/verify", headers=h("admin-key")).json()
    assert v["ok"] and v["records"] >= 2


def test_missing_or_unknown_key(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    assert client.post("/v1/decisions", json={"action": "x"}).status_code == 401
    assert client.post("/v1/decisions", headers=h("nope"), json={"action": "x"}).status_code == 401


def test_a_repeat_points_at_the_open_request(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    a, b = decide(client, 1500), decide(client, 1500)
    assert not a["repeat"] and b["repeat"] and b["request_id"] == a["request_id"]
    assert b["tier"] == 3 and b["token"] is None and b["state"] == "awaiting_step_up"


def test_the_api_sweeps_while_it_runs(env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import threading

    client, _ = env
    swept = threading.Event()
    monkeypatch.setattr("verita_gateway.sweeper.Sweeper.run_once", lambda self: swept.set() or 0)
    monkeypatch.setattr("random.uniform", lambda a, b: 0.0001)
    with client:  # entering the client starts the app the way a server does
        assert swept.wait(5)
    assert not any(t.name == "verita-sweeper" for t in threading.enumerate())


def test_a_caller_can_report_an_unknown_outcome(env) -> None:  # type: ignore[no-untyped-def]
    client, _ = env
    d = decide(client, 300)
    r = client.post(f"/v1/executions/{d['request_id']}/result", headers=h("agent-key", "k"),
                    json={"token": d["token"], "ok": False, "error": "timeout", "outcome_unknown": True})
    assert r.json()["state"] == "needs_reconciliation" and decide(client, 300)["repeat"]


def test_first_limits_are_per_tenant_and_the_lowest_wins() -> None:
    from verita_api.config import first_limits

    cfg = {"tenants": {"acme": "x", "globex": "y"}, "keys": [
        {"tenant": "acme", "principal": "Maya@acme", "approval_limit": 15000},
        {"tenant": "acme", "principal": "maya@acme"}, {"tenant": "globex", "principal": "bo@globex"}]}
    assert first_limits(cfg, "") == {"acme": {"maya@acme": 15000}, "globex": {}}
    assert first_limits(cfg, '{"maya@acme": 50000, "ravi@acme": 900}')["acme"] == {"maya@acme": 15000,
                                                                                    "ravi@acme": 900}


def test_configured_limits_reach_the_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from verita_api.config import build_settings

    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"tenants": {"acme": str(ROOT / "policies" / "fintech")}, "keys": [
        {"key": "k", "tenant": "acme", "principal": "maya@acme", "scopes": ["reviewer"], "approval_limit": 15000}]}))
    for name in ("VERITA_DSN", "VERITA_APPROVAL_LIMITS", "VERITA_SIGNING_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERITA_CONFIG", str(cfg))
    assert build_settings().gateway.approvers.settings("acme").limits == {"maya@acme": 15000}


# ---- the standalone server has no facts provider ---------------------------------------------------
def test_the_standalone_api_escalates_refunds_unless_callers_are_trusted(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from verita_api.config import build_settings

    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"tenants": {"acme": str(ROOT / "policies" / "fintech")}, "keys": [
        {"key": "agent-key", "tenant": "acme", "principal": "bot", "scopes": ["agent"]}]}))
    for name in ("VERITA_DSN", "VERITA_APPROVAL_LIMITS", "VERITA_SIGNING_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERITA_CONFIG", str(cfg))
    settings = build_settings()
    client, book = TestClient(create_app(settings)), settings.gateway.approvers

    def refund(amount: float, payment: str = "pay_1", so_far: float = 0) -> dict[str, Any]:
        r = client.post("/v1/decisions", headers=h("agent-key"), json={
            "action": "refund_payment", "args": {"payment_id": payment, "amount": amount},
            "context": {"profile": {"standing": "good"}, "history": {
                "refunds_30d": 0, "payment_amount": 400, "refunded_so_far": so_far}}})
        assert r.status_code == 200
        return dict(r.json())

    off = refund(100)
    assert off["tier"] == 3 and not off["token"]
    p = book.propose_trust_caller_facts("acme", True, proposer="ravi", note="our backend reads the facts")
    book.publish("acme", p.id, approver="neha", reason="agreed")
    on = refund(300)
    assert on["tier"] == 0 and on["token"]
    done = client.post(f"/v1/executions/{on['request_id']}/result", headers=h("agent-key", "k" * 10),
                       json={"token": on["token"], "ok": True, "reference": "rf_1"})
    assert done.status_code == 200 and done.json()["state"] == "executed"
    forged = refund(200)  # says nothing was refunded; 300 of 400 was
    assert forged["tier"] == 3 and not forged["token"] and forged["policy"]["clause"] == "RF-7"


@pytest.mark.parametrize(("body", "state"), [
    ({"ok": True, "reference": "rf_1"}, "needs_reconciliation"), ({"ok": False, "error": "declined"}, "blocked")])
def test_a_report_that_fails_the_check_is_not_lost(env, body, state) -> None:  # type: ignore[no-untyped-def]
    """The caller already moved the money, so "blocked" would be wrong and would free the payment for another refund."""
    client, _ = env

    def ask() -> dict[str, Any]:
        return dict(client.post("/v1/decisions", headers=h("agent-key"), json={
            "action": "refund_payment", "args": {"payment_id": "pay_9", "amount": 300}, "context": CTX}).json())

    d = ask()
    kill = {"action": "refund_payment", "on": True, "reason": "incident"}
    client.post("/v1/kill-switch", headers=h("admin-key"), json=kill)
    r = client.post(f"/v1/executions/{d['request_id']}/result", headers=h("agent-key", "k" * 10),
                    json={"token": d["token"], **body}).json()
    client.post("/v1/kill-switch", headers=h("admin-key"), json={**kill, "on": False})
    assert r["state"] == state
    if state == "needs_reconciliation":
        assert r["result"]["detail"]["reported_reference"] == "rf_1"
        assert ask()["request_id"] == d["request_id"]  # still held: no second refund


def test_a_server_set_up_from_the_environment_takes_signed_events(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from verita_api.config import build_settings
    from verita_connectors.payments import sign_webhook

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"tenants": {"acme": str(ROOT / "policies" / "fintech")}, "keys": []}))
    for name in ("VERITA_DSN", "RAZORPAY_KEY_ID", "RAZORPAY_TENANT", "RAZORPAY_WEBHOOK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERITA_CONFIG", str(cfg))
    body = b'{"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_1", "amount": 100, ' \
           b'"status": "captured"}}}}'
    path, sig = "/v1/webhooks/razorpay", {"X-Razorpay-Signature": sign_webhook(body, "whsec")}
    assert TestClient(create_app(build_settings())).post(path, content=body, headers=sig).status_code == 404
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec")
    settings = build_settings()
    client = TestClient(create_app(settings))
    assert client.post(path, content=body).status_code == 400 and settings.evidence.records("acme") == []
    assert client.post(path, content=body, headers=sig).status_code == 200
    assert client.post(path, content=body, headers=sig).json()["duplicate"]
    assert [r.kind for r in settings.evidence.records("acme")] == ["webhook_received"]


# ---- the chat assistant's key ----------------------------------------------------------------
def _ask(client: TestClient, key: str = "intake-key", **claims: Any) -> Any:
    return client.post("/v1/decisions", headers=h(key), json={
        "action": "refund_payment", "args": {"payment_id": "pay_1", "amount": 300}, "context": CTX, **claims})


def _evidence(client: TestClient, kind: str) -> list[dict[str, Any]]:
    ev = client.app.state.evidence  # type: ignore[attr-defined]
    return [ev.payloads("acme")[r.seq] for r in ev.records("acme") if r.kind == kind]


def _allow(client: TestClient) -> None:
    book = client.app.state.gateway.approvers  # type: ignore[attr-defined]
    p = book.propose_assistant_money("acme", True, proposer="ravi", note="x")
    book.publish("acme", p.id, approver="neha", reason="ok")


CLAIMS = {"by_assistant": False, "assistant_money": True, "scopes": ["agent"], "principal": "support-bot",
          "requested_by": "maya@acme"}


@pytest.mark.parametrize("claims", [{}, CLAIMS])
def test_the_assistants_key_cannot_ask_for_money_whatever_the_body_says(env, claims) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    r = _ask(client, **claims)
    assert r.status_code == 403 and r.json()["error"] == "AssistantRefused" and "token" not in r.json()
    (seen,) = _evidence(client, "assistant_refused")
    assert seen["claims_ignored"] == sorted(claims) and seen["requested_by"] == "chat-assistant"
    assert client.app.state.gateway.list_requests("acme") == [] and bank.calls == 0


def test_once_allowed_the_claims_are_still_ignored_and_flagged(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    _allow(client)
    d = _ask(client, **CLAIMS).json()
    (seen,) = _evidence(client, "decision")
    assert seen["claims_ignored"] == sorted(CLAIMS) and seen["by_assistant"] and seen["assistant_money_allowed"]
    rec = client.app.state.gateway.get("acme", d["request_id"])
    assert rec.by_assistant and rec.request.requested_by == "chat-assistant"
    done = client.post("/v1/executions", headers=h("intake-key", "k" * 10),
                       json={"request_id": d["request_id"], "token": d["token"]})
    assert done.json()["state"] == "executed" and bank.calls == 1


def test_the_assistants_key_opens_nothing_else(env) -> None:  # type: ignore[no-untyped-def]
    client, bank = env
    d = decide(client, 300)  # the back office's own request; its token leaked
    run = {"request_id": d["request_id"], "token": d["token"]}
    calls = [("/v1/executions", run), (f"/v1/executions/{d['request_id']}/result", {"token": d["token"], "ok": True}),
             (f"/v1/requests/{d['request_id']}/approve", {"reason": "x"}),
             (f"/v1/requests/{d['request_id']}/step-up", {"method": "sms"}),
             ("/v1/kill-switch", {"on": True, "reason": "x"})]
    for path, body in calls:
        assert client.post(path, headers=h("intake-key", "k" * 10), json=body).status_code == 403, path
    assert client.get(f"/v1/requests/{d['request_id']}", headers=h("intake-key")).status_code == 403
    assert bank.calls == 0


@pytest.mark.parametrize("other", ["agent", "verifier", "reviewer", "admin"])
def test_the_intake_scope_stands_alone(other: str) -> None:
    with pytest.raises(ValueError, match="can't combine"):
        ApiKey("acme", "chat-assistant", frozenset({"intake", other}))

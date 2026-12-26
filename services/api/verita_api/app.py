"""Verita decision API.

API keys carry scopes, so the agent that proposes actions can never approve them:

    agent     decide, execute, read requests
    intake    the chat assistant: open or join cases, decide and execute what it asked for itself. No action that
              handles money, unless the tenant's governed setting `assistant_money` allows it. Never with other scopes
    verifier  confirm step-up verification (the host app's OTP/passkey service)
    reviewer  approve or reject
    admin     kill switch, evidence verification

Execution modes:
    managed   POST /v1/executions             Verita calls the configured connector
    advisory  POST /v1/executions/{id}/result the caller executed it and reports the outcome
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from verita_gateway import (
    ApprovalRefused,
    AssistantRefused,
    Connector,
    DecisionRequest,
    ExecutionResult,
    Gateway,
    GatewayError,
    InvalidTransition,
    NotFound,
    Sweeper,
    Tier,
    TokenError,
    verify_chain,
)
from verita_gateway.evidence import EvidenceStore

SCOPES = {"agent", "intake", "verifier", "reviewer", "admin"}


@dataclass(frozen=True)
class ApiKey:
    tenant_id: str
    principal: str  # who is acting: "support-bot", "otp-service", "maya@lender"
    scopes: frozenset[str]

    def __post_init__(self) -> None:
        if "intake" in self.scopes and len(self.scopes) > 1:
            raise ValueError(f"the key of {self.principal} can't combine the 'intake' scope with another one")


@dataclass
class Settings:
    gateway: Gateway
    evidence: EvidenceStore
    api_keys: dict[str, ApiKey] = field(default_factory=dict)  # sha256(key) -> ApiKey
    token_ttl_seconds: int = 300
    routers: list[APIRouter] = field(default_factory=list)  # signed webhooks from providers; they check themselves
    sweep_seconds: float = 60  # how often unfinished requests are settled; 0 turns it off


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def authenticate(api_keys: dict[str, ApiKey], authorization: str | None, *scopes: str) -> ApiKey:
    """The key behind an Authorization header, if it has one of these scopes."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer key")
    digest = hash_key(authorization.removeprefix("Bearer ").strip())
    key = next((v for k, v in api_keys.items() if hmac.compare_digest(k, digest)), None)
    if key is None:
        raise HTTPException(401, "unknown key")
    if not key.scopes & set(scopes):
        raise HTTPException(403, f"key lacks the '{' or '.join(scopes)}' scope")
    return key


class ReportedResult:
    """Advisory mode: the caller already executed; this hands its reported outcome to the gateway."""

    def __init__(self, result: ExecutionResult) -> None:
        self.reported = result  # tells the gateway that it already ran

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        return self.reported


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # unknown fields do nothing; evidence names those an assistant sent

    action: str
    args: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None
    trust_floor: Tier = Tier.AUTO
    trust_signals: list[str] = Field(default_factory=list)
    channel: str = "api"
    subject: str = ""


class StepUpIn(BaseModel):
    method: str


class ReviewIn(BaseModel):
    reason: str


class ExecutionIn(BaseModel):
    request_id: str
    token: str


class ReportIn(BaseModel):
    token: str
    ok: bool
    reference: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    outcome_unknown: bool = False  # not ok, but it may have gone through: a person has to check


class KillIn(BaseModel):
    action: str = "*"
    on: bool
    reason: str


def create_app(settings: Settings) -> FastAPI:
    gw = settings.gateway

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        sweeper = Sweeper(gw, settings.sweep_seconds).start()
        try:
            yield
        finally:
            sweeper.stop()

    app = FastAPI(title="Verita decision API", version="0.1.0", lifespan=lifespan)

    def auth(*scopes: str) -> Any:
        def dep(authorization: Annotated[str | None, Header()] = None) -> ApiKey:
            return authenticate(settings.api_keys, authorization, *scopes)
        return Depends(dep)

    def own_request(key: ApiKey, request_id: str) -> None:
        """An assistant's key only runs what an assistant asked for, even if it got hold of another token."""
        if "intake" in key.scopes and not gw.get(key.tenant_id, request_id).by_assistant:
            raise HTTPException(403, "this key can only run its own requests")

    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        code = (404 if isinstance(exc, NotFound) else 409 if isinstance(exc, InvalidTransition)
                else 403 if isinstance(exc, ApprovalRefused | AssistantRefused) else 400)
        return JSONResponse({"error": type(exc).__name__, "detail": str(exc)}, status_code=code)

    @app.exception_handler(TokenError)
    async def token_error(_: Request, exc: TokenError) -> JSONResponse:
        return JSONResponse({"error": "TokenError", "detail": str(exc)}, status_code=403)

    def token_payload(token: str | None) -> dict[str, Any]:
        return {"token": token, "token_expires_in": settings.token_ttl_seconds if token else None}

    @app.post("/v1/decisions")
    def decide(body: DecisionIn, key: ApiKey = auth("agent", "intake")) -> dict[str, Any]:
        extra = {"request_id": body.request_id} if body.request_id else {}
        req = DecisionRequest(tenant_id=key.tenant_id, action=body.action, args=body.args, context=body.context,
                              trust_floor=body.trust_floor, trust_signals=body.trust_signals,
                              channel=body.channel, subject=body.subject, **extra)
        assistant = "intake" in key.scopes  # from the key only
        if assistant:
            req.requested_by = key.principal
        ignored = [name[:60] for name in list(body.model_extra or {})[:20]] if assistant else []
        out = gw.decide(req, by_assistant=assistant, claims_ignored=ignored)
        d = out.decision
        return {
            "request_id": d.request_id, "decision_id": d.decision_id, "state": out.state.value,
            "repeat": out.repeat,
            "tier": int(d.tier), "policy": {"id": d.policy_id, "version": d.policy_version, "clause": d.matched_clause,
                                            "hash": d.policy_hash},
            "rationale": d.rationale, "customer_message": d.customer_message, **token_payload(out.token),
        }

    @app.post("/v1/requests/{request_id}/step-up")
    def step_up(request_id: str, body: StepUpIn, key: ApiKey = auth("verifier")) -> dict[str, Any]:
        token = gw.confirm_step_up(key.tenant_id, request_id, method=f"{body.method} by {key.principal}")
        return {"request_id": request_id, "state": "authorized", **token_payload(token)}

    @app.post("/v1/requests/{request_id}/approve")
    def approve(request_id: str, body: ReviewIn, key: ApiKey = auth("reviewer")) -> dict[str, Any]:
        token = gw.approve(key.tenant_id, request_id, approver=key.principal, reason=body.reason)
        return {"request_id": request_id, "state": "authorized", **token_payload(token)}

    @app.post("/v1/requests/{request_id}/reject")
    def reject(request_id: str, body: ReviewIn, key: ApiKey = auth("reviewer")) -> dict[str, Any]:
        gw.reject(key.tenant_id, request_id, approver=key.principal, reason=body.reason)
        return {"request_id": request_id, "state": "rejected"}

    @app.get("/v1/requests/{request_id}")
    def get_request(request_id: str, key: ApiKey = auth("agent")) -> dict[str, Any]:
        return gw.get(key.tenant_id, request_id).model_dump(mode="json")

    @app.post("/v1/executions")
    def execute(body: ExecutionIn, idempotency_key: Annotated[str, Header()],
                key: ApiKey = auth("agent", "intake")) -> dict[str, Any]:
        own_request(key, body.request_id)
        result = gw.execute(key.tenant_id, body.request_id, token=body.token, idempotency_key=idempotency_key)
        state = gw.get(key.tenant_id, body.request_id).state.value
        return {"request_id": body.request_id, "state": state, "result": result.model_dump(mode="json")}

    @app.post("/v1/executions/{request_id}/result")
    def report(request_id: str, body: ReportIn, idempotency_key: Annotated[str, Header()],
               key: ApiKey = auth("agent", "intake")) -> dict[str, Any]:
        own_request(key, request_id)
        reported: Connector = ReportedResult(ExecutionResult(ok=body.ok, reference=body.reference,
                                                             detail=body.detail, error=body.error,
                                                             outcome_unknown=body.outcome_unknown and not body.ok))
        result = gw.execute(key.tenant_id, request_id, token=body.token, idempotency_key=idempotency_key,
                            connector=reported)
        state = gw.get(key.tenant_id, request_id).state.value
        return {"request_id": request_id, "state": state, "result": result.model_dump(mode="json")}

    @app.post("/v1/kill-switch")
    def kill_switch(body: KillIn, key: ApiKey = auth("admin")) -> dict[str, Any]:
        if body.on:
            gw.kill(key.tenant_id, body.action, by=key.principal, reason=body.reason)
        else:
            gw.revive(key.tenant_id, body.action, by=key.principal, reason=body.reason)
        return {"action": body.action, "on": body.on}

    @app.get("/v1/evidence/verify")
    def evidence_verify(key: ApiKey = auth("admin")) -> dict[str, Any]:
        records = settings.evidence.records(key.tenant_id)
        report = verify_chain(records, settings.evidence.payloads(key.tenant_id))
        head = records[-1].hash if records else None
        return {"ok": report.ok, "records": report.checked, "head_hash": head, "first_bad_seq": report.first_bad_seq,
                "reason": report.reason, "erased_payloads": report.erased_payloads}

    for router in settings.routers:
        app.include_router(router)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app

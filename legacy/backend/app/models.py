from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


Intent = Literal["fee_reversal", "replacement_card", "credit_limit_increase", "other"]
Action = Literal["approve", "deny", "escalate", "draft_approve", "draft_deny"]


class Account(BaseModel):
    id: str
    customer_name: str = "Demo Customer"
    card_type: str = "Zenith Reserve"
    tenure_years: float
    standing: Literal["good", "flagged"]
    credit_limit: int
    current_balance: float = 0
    fee_reversal_history: list[str] = Field(default_factory=list)


class ServiceRequest(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    account_id: str = "A1001"
    intent: Intent
    entities: dict[str, Any]
    tier: int | None = None
    status: Literal["pending", "approved", "rejected", "executed", "failed", "awaiting_customer_submit_confirmation", "cancelled"] = "pending"
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    resolved_at: datetime | None = None
    raw_utterance: str


class PolicyDecision(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    request_id: str
    action: Action
    rationale: str
    policy_id: str = "none"
    policy_version: str
    matched_clause: str = "none"
    intent_confidence: float
    policy_match_confidence: float
    intent: Intent
    tier: int
    policy_recommended_tier: int | None = None
    account_id: str
    entities: dict[str, Any] = Field(default_factory=dict)
    checks: list[dict[str, Any]] = Field(default_factory=list)
    adverse_action_notice: str | None = None
    execution_required: bool = False
    step_up_required: bool = False


class TrustEvaluation(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    service_request_id: str
    identity_verification_result: str = "normal"
    session_trust_result: str = "normal"
    request_consistency_result: str = "normal"
    service_abuse_result: str = "normal"
    prompt_safety_result: str = "clean"
    aggregate_floor_tier: int = 0
    checks: list[dict[str, Any]] = Field(default_factory=list)
    sanitized_utterance: str | None = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class LedgerEntry(BaseModel):
    id: int
    service_request_id: str | None = None
    policy_decision_id: str | None = None
    trust_evaluation_id: str | None = None
    action_taken: str | None = None
    result: str | None = None
    decision: dict[str, Any]
    trust_evaluation: dict[str, Any] | None = None
    prior_hash: str
    hash: str
    timestamp: datetime


class ChatIn(BaseModel):
    account_id: str = "A1001"
    session_id: str = "demo-session"
    utterance: str
    clarification: str | None = None


class ChatOut(BaseModel):
    request: ServiceRequest
    decision: PolicyDecision
    reply: str
    execution: dict[str, Any] | None = None
    ledger_entry: LedgerEntry | None = None
    trust_evaluation: TrustEvaluation | None = None
    final_tier: int | None = None
    clarification_question: str | None = None
    case_file: dict[str, Any] | None = None

"""Core data model for governed actions.

Nothing here knows about any business domain. Domain meaning lives in policy packs
(YAML) and connectors.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def canonical_json(value: Any) -> str:
    """Deterministic JSON used for every hash in the system."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def args_hash(args: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(args))


class Tier(IntEnum):
    """Autonomy tiers. Higher is stricter."""

    AUTO = 0  # execute now
    STEP_UP = 1  # verify the customer first
    APPROVAL = 2  # a human must approve
    ESCALATE = 3  # hand off to a human, no execution path


class RiskClass(StrEnum):
    READ = "read"
    REVERSIBLE = "reversible"
    MONEY_MOVEMENT = "money_movement"
    IRREVERSIBLE = "irreversible"
    IDENTITY_CHANGE = "identity_change"
    CREDIT_DECISION = "credit_decision"


# Minimum tier per risk class. A tenant policy can be stricter, never looser.
CLASS_FLOORS: dict[RiskClass, Tier] = {
    RiskClass.READ: Tier.AUTO,
    RiskClass.REVERSIBLE: Tier.AUTO,
    RiskClass.MONEY_MOVEMENT: Tier.AUTO,
    RiskClass.IRREVERSIBLE: Tier.AUTO,
    RiskClass.IDENTITY_CHANGE: Tier.STEP_UP,
    RiskClass.CREDIT_DECISION: Tier.APPROVAL,
}

MONEY_CLASSES = frozenset({RiskClass.MONEY_MOVEMENT, RiskClass.IRREVERSIBLE})
WRITE_CLASSES = frozenset(c for c in RiskClass if c is not RiskClass.READ)


class CumulativeRule(BaseModel):
    """Add up what was already paid back on one target. The names are facts under `history`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: str  # the argument naming what is paid back
    original: str  # the amount captured or charged, from the tenant's facts
    so_far: str  # worked out by the gateway
    remaining: str  # worked out by the gateway


class ActionSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    risk_class: RiskClass
    description: str = ""
    required_args: tuple[str, ...] = ()
    exclusive_on: tuple[str, ...] = ()  # args naming the target; only one open request per target at a time
    amount_arg: str | None = None  # the argument that holds the money at stake; policy loading says who needs one
    amount_unit: Literal["rupees", "paise"] = "rupees"
    cumulative: CumulativeRule | None = None

    @model_validator(mode="after")
    def _named_args_are_required(self) -> ActionSpec:
        if extra := set(self.exclusive_on) - set(self.required_args):
            raise ValueError(f"exclusive_on must also be in required_args: {', '.join(sorted(extra))}")
        if self.amount_arg is not None and self.amount_arg not in self.required_args:
            raise ValueError(f"amount_arg must also be in required_args: {self.amount_arg}")
        if self.cumulative and (self.amount_arg is None or self.cumulative.target not in self.required_args):
            raise ValueError("cumulative needs amount_arg, and its target in required_args")
        return self

    @property
    def moves_money(self) -> bool:
        return self.risk_class in MONEY_CLASSES

    def rupees(self, args: dict[str, Any]) -> float | None:
        """The amount in rupees, or None when it can't be read. None never means "small"."""
        value = args.get(self.amount_arg) if self.amount_arg else None
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
            return None
        return value / 100 if self.amount_unit == "paise" else float(value)

    def exclusive_key(self, args: dict[str, Any]) -> str | None:
        """Hash of the target, ignoring case and surrounding spaces: 'utr1 ' and 'UTR1' are the same payment."""
        if not self.exclusive_on:
            return None
        target = [str(args.get(a)).strip().casefold() for a in self.exclusive_on]
        return sha256_hex(canonical_json([self.name, *target]))

    @property
    def is_write(self) -> bool:
        return self.risk_class in WRITE_CLASSES


class Clause(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    when: str  # CEL expression over {args, profile, history, ...}
    tier: Tier
    reason: str  # internal rationale, shown to reviewers and auditors
    message: str = ""  # customer-safe template, ${name} placeholders from args


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    version: str
    action: ActionSpec
    clauses: tuple[Clause, ...]
    default_tier: Tier = Tier.ESCALATE
    default_reason: str = "No clause matched; escalated for human review."
    content_hash: str = ""


class DecisionRequest(BaseModel):
    tenant_id: str
    request_id: str = Field(default_factory=lambda: new_id("req"))
    action: str
    args: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)  # profile, history, channel facts
    trust_floor: Tier = Tier.AUTO
    trust_signals: list[str] = Field(default_factory=list)
    channel: str = "api"
    subject: str = ""  # the customer or account the action is about
    requested_by: str = ""  # the person or agent asking; they can never approve their own request


class Decision(BaseModel):
    decision_id: str = Field(default_factory=lambda: new_id("dec"))
    tenant_id: str
    request_id: str
    action: str
    risk_class: RiskClass
    tier: Tier
    policy_tier: Tier
    class_floor: Tier
    trust_floor: Tier
    policy_id: str
    policy_version: str
    policy_hash: str
    matched_clause: str | None
    rationale: str
    customer_message: str  # what the customer is told now
    completion_message: str = ""  # what they are told once it has executed
    args_hash: str
    evaluation_errors: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class RequestState(StrEnum):
    DECIDED = "decided"
    AWAITING_STEP_UP = "awaiting_step_up"
    AWAITING_APPROVAL = "awaiting_approval"
    ESCALATED = "escalated"
    AUTHORIZED = "authorized"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"
    BLOCKED = "blocked"  # stopped before the connector: stricter on fresh facts, kill switch, or facts unreadable
    REJECTED = "rejected"
    COMPENSATED = "compensated"
    # Final: it ran, and later the provider itself said that it failed. It no longer counts as done.
    REVERSED_BY_PROVIDER = "reversed_by_provider"
    # The connector was called but nobody knows whether it worked: a person has to check the system of record.
    NEEDS_RECONCILIATION = "needs_reconciliation"


# While a request is in one of these, its action may still happen (or may have happened), so its target stays
# taken. The Postgres index requests_one_open_per_target lists the same states.
HOLDING_STATES = frozenset({RequestState.AWAITING_STEP_UP, RequestState.AWAITING_APPROVAL, RequestState.AUTHORIZED,
                            RequestState.EXECUTING, RequestState.NEEDS_RECONCILIATION})


class ProviderCheck(BaseModel):
    """What the provider says about an attempt. `found` is None when it can't tell."""

    found: bool | None
    reference: str | None = None
    detail: str = ""


class ProviderReversal(BaseModel):
    """The provider says that a write which had gone through failed after all.

    Only a connector's own status lookup, or an event whose signature was checked, may produce one. Never a caller.
    """

    reference: str  # the provider's id for the write
    target: str  # what it was made on
    amount: float | None  # in the unit of the action's amount argument
    key: str | None = None  # the idempotency key it was made with, if the provider keeps it
    proof: str = ""  # SHA-256 of the signed event, or what the lookup said


class ExecutionResult(BaseModel):
    ok: bool
    reference: str | None = None  # system-of-record id from the connector
    detail: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    outcome_unknown: bool = False  # set by a connector whose call may or may not have taken effect (e.g. a timeout)


class RequestRecord(BaseModel):
    request: DecisionRequest
    decision: Decision
    state: RequestState
    approver: str | None = None
    approval_reason: str | None = None
    result: ExecutionResult | None = None
    updated_at: datetime = Field(default_factory=utcnow)
    caller_facts_trusted: bool = False  # decided on facts nobody verified, because the tenant allows it
    by_assistant: bool = False  # the chat assistant asked. Set from who is calling, never from what they sent
    # Sections of the facts only the caller knew when it was decided. `request.context` holds all facts used.
    caller_facts: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None  # of the execution attempt; a request only ever has one
    exclusive_key: str | None = None  # the target this request holds while it is open (ActionSpec.exclusive_on)
    reconcile_first_by: str | None = None  # said "it did not happen"; a second person has to confirm
    reconcile_first_reason: str | None = None
    connector_called_at: datetime | None = None  # stored just before the call, so a crash can be told apart
    provider_asked_at: datetime | None = None  # last time the sweeper asked the provider about an unclear outcome
    suggested_at: datetime | None = None  # the provider still had no record of it once its settlement window passed


class EvidenceRecord(BaseModel):
    """One link in a tenant's hash chain.

    The chain hashes `payload_hash`, not the payload, so personal data can be erased
    from the payload store without breaking verification.
    """

    tenant_id: str
    seq: int
    kind: str
    request_id: str
    payload_hash: str
    prev_hash: str
    hash: str
    ts: str

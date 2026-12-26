"""The gateway: decide, authorise, execute, record.

Lifecycle of a request:

    decide -> tier 0 -> AUTHORIZED (token issued)
           -> tier 1 -> AWAITING_STEP_UP  --confirm_step_up--> AUTHORIZED (token issued)
           -> tier 2 -> AWAITING_APPROVAL --approve-->         AUTHORIZED (token issued)
           -> tier 3 -> ESCALATED (no execution path; a human handles it outside)
    AUTHORIZED --execute(token, idempotency key)--> EXECUTING -> EXECUTED | FAILED | BLOCKED | NEEDS_RECONCILIATION

EXECUTING always ends. Anything that goes wrong before the connector is called blocks the request; an unknown
outcome after the call needs reconciliation and is never retried. If the process itself dies, the stored
`connector_called_at` says which of the two applies, and `recover_stalled` (or a retry) settles the request.

EXECUTED can still end in REVERSED_BY_PROVIDER, when the provider itself says the write failed afterwards.

Execution is only possible from AUTHORIZED, only with a valid single-use token bound to
the request, and the state change to EXECUTING is a compare-and-set, so the same request
can never execute twice. Every step appends an evidence record.
"""

from __future__ import annotations

import contextlib
import math
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Protocol

from .approvers import ApproverBook
from .approvers import person as _person
from .cumulative import hundredths, with_cumulative
from .evidence import EvidenceStore
from .governance import GovernanceStore, InMemoryGovernanceStore, PublishedPolicy
from .models import (
    HOLDING_STATES,
    MONEY_CLASSES,
    Decision,
    DecisionRequest,
    ExecutionResult,
    ProviderCheck,
    ProviderReversal,
    RequestRecord,
    RequestState,
    RiskClass,
    Tier,
    args_hash,
    utcnow,
)
from .policy import CompiledPolicy, PolicyRegistry, load_policy_text
from .tiers import combine
from .tokens import TokenError, TokenSigner, TokenVerifier


class GatewayError(Exception):
    pass


class NotFound(GatewayError):
    pass


class InvalidTransition(GatewayError):
    pass


class TargetTaken(InvalidTransition):
    """The state would hold the request's target, but another open request already does."""


class StillExecuting(InvalidTransition):
    """The provider's news arrived before our own call ended. Try again shortly."""


class NotSent(Exception):
    """A connector raises this when it is certain nothing reached the provider: bad arguments, missing
    configuration, no connection. The request fails and its target is free again. The message goes into evidence.

    Any other exception means the action may have happened, and the request waits for a person."""


class ApprovalRefused(GatewayError):
    """The approver's limit doesn't cover this request."""


class AssistantRefused(GatewayError):
    """The chat assistant asked for an action that handles money, and the tenant hasn't allowed that."""


class Connector(Protocol):
    """May also offer `check(action, args, idempotency_key) -> ProviderCheck | None`: a read that says whether that
    attempt happened, or None if there is nothing to ask. Closing a reconciliation uses it.

    And `paid_back(action, target) -> Iterable[PaidBack]`: what the provider has already paid back on a target, failed
    ones left out, for policies with a `cumulative` rule. It must raise when it can't tell.

    And `settlement_window: timedelta` (default 48 hours): how long after the call the provider may still show it.
    After that, "no record of it" is worth suggesting to the reviewers as "it did not happen".

    And `reversal(action, args, idempotency_key, reference) -> ProviderReversal | None`: a read that says whether that
    write failed after it had gone through. None if it hasn't."""

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult: ...


SETTLEMENT_WINDOW = timedelta(hours=48)
ASK_AGAIN_AFTER = timedelta(hours=1)  # how often the sweeper repeats a question the provider hasn't settled


class AsyncConnector(Protocol):
    async def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult: ...


class ContextProvider(Protocol):
    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        """Read the facts the policy depends on: when a request is decided, and again right before a write.

        Whatever top-level sections this returns replace the caller's. Raising at decision time escalates the request.
        Return None when this provider has no source of its own for the action. An action with money at stake then
        escalates, or is blocked if it was about to run. For any other action the caller's context stands, as do the
        caller's sections this didn't return.
        """


class ChainedContextProvider:
    """Ask several providers in order; the first one that knows the action answers."""

    def __init__(self, *providers: ContextProvider) -> None:
        self.providers = providers

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        for provider in self.providers:
            fresh = provider.fresh_context(request)
            if fresh is not None:
                return fresh
        return None


class RequestStore(Protocol):
    def put(self, record: RequestRecord) -> None: ...

    def create(self, record: RequestRecord) -> RequestRecord | None:
        """Insert a new request, atomically. If an open request holds the same exclusive key, insert nothing and
        return that one. Raises InvalidTransition if the request id was used before."""

    def holder(self, tenant_id: str, exclusive_key: str) -> RequestRecord | None:
        """The open request that holds this target."""

    def get(self, tenant_id: str, request_id: str) -> RequestRecord: ...

    def transition(self, tenant_id: str, request_id: str, allowed: set[RequestState],
                   to: RequestState, **updates: Any) -> RequestRecord:
        """Compare-and-set. Raises TargetTaken if `to` holds the target and another open request has it."""

    def get_idempotent(self, tenant_id: str, key: str) -> tuple[str, ExecutionResult] | None: ...

    def put_idempotent(self, tenant_id: str, key: str, request_id: str, result: ExecutionResult) -> None: ...

    def for_target(self, tenant_id: str, action: str, arg: str, value: str,
                   states: Collection[RequestState]) -> list[RequestRecord]:
        """Every request for this action whose argument has this value (ignoring case and surrounding spaces), however
        many there are: callers add them up."""

    def list(self, tenant_id: str, states: set[RequestState] | None = None, limit: int = 200) -> list[RequestRecord]:
        ...


class InMemoryRequestStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str], RequestRecord] = {}
        self._idem: dict[tuple[str, str], tuple[str, ExecutionResult]] = {}
        self._lock = threading.Lock()

    def put(self, record: RequestRecord) -> None:
        with self._lock:
            self._records[(record.request.tenant_id, record.request.request_id)] = record

    def create(self, record: RequestRecord) -> RequestRecord | None:
        tenant_id, key = record.request.tenant_id, record.exclusive_key
        with self._lock:
            if (tenant_id, record.request.request_id) in self._records:
                raise InvalidTransition(f"request id {record.request.request_id} was already used")
            holder = self._holder(tenant_id, key) if key else None
            if holder is None:
                self._records[(tenant_id, record.request.request_id)] = record
            return holder.model_copy(deep=True) if holder else None

    def _holder(self, tenant_id: str, key: str) -> RequestRecord | None:
        return next((r for (t, _), r in self._records.items() if t == tenant_id
                     and r.exclusive_key == key and r.state in HOLDING_STATES), None)

    def holder(self, tenant_id: str, exclusive_key: str) -> RequestRecord | None:
        with self._lock:
            holder = self._holder(tenant_id, exclusive_key)
            return holder.model_copy(deep=True) if holder else None

    def get(self, tenant_id: str, request_id: str) -> RequestRecord:
        try:
            return self._records[(tenant_id, request_id)].model_copy(deep=True)
        except KeyError as exc:
            raise NotFound(f"request {request_id} not found") from exc

    def transition(self, tenant_id: str, request_id: str, allowed: set[RequestState],
                   to: RequestState, **updates: Any) -> RequestRecord:
        with self._lock:
            rec = self._records.get((tenant_id, request_id))
            if rec is None:
                raise NotFound(f"request {request_id} not found")
            if rec.state not in allowed:
                raise InvalidTransition(f"request {request_id} is {rec.state.value}; cannot move to {to.value}")
            new = rec.model_copy(update={"state": to, "updated_at": utcnow(), **updates})
            if to in HOLDING_STATES and rec.state not in HOLDING_STATES and new.exclusive_key \
                    and self._holder(tenant_id, new.exclusive_key) is not None:
                raise TargetTaken(f"another open request holds the target of {request_id}")
            self._records[(tenant_id, request_id)] = new
            return new.model_copy(deep=True)

    def get_idempotent(self, tenant_id: str, key: str) -> tuple[str, ExecutionResult] | None:
        return self._idem.get((tenant_id, key))

    def put_idempotent(self, tenant_id: str, key: str, request_id: str, result: ExecutionResult) -> None:
        with self._lock:
            self._idem.setdefault((tenant_id, key), (request_id, result))

    def for_target(self, tenant_id: str, action: str, arg: str, value: str,
                   states: Collection[RequestState]) -> list[RequestRecord]:
        with self._lock:
            rows = [r for (t, _), r in self._records.items()
                    if t == tenant_id and r.request.action == action and r.state in states]
        return [r.model_copy(deep=True) for r in rows
                if str(r.request.args.get(arg)).strip().casefold() == value.strip().casefold()]

    def list(self, tenant_id: str, states: set[RequestState] | None = None, limit: int = 200) -> list[RequestRecord]:
        rows = [r for (t, _), r in self._records.items() if t == tenant_id and (states is None or r.state in states)]
        return [r.model_copy(deep=True) for r in sorted(rows, key=lambda r: r.updated_at, reverse=True)[:limit]]


GENERIC_MESSAGES = {
    Tier.STEP_UP: "Before I go ahead, I need to quickly verify it's you.",
    Tier.APPROVAL: "This needs a quick review by our team. I'll update you as soon as it's done.",
    Tier.ESCALATE: "I've passed this to our team with all the details, so you won't need to repeat yourself.",
}

# The earlier request for the same target is still open. Nothing here says how it will end.
REPEAT_MESSAGE = ("There's already an open request for this, and it's being checked, so I haven't started another one. "
                  "We'll update you as soon as it's settled.")
REPEAT_NEEDS_CODE = ("There's already an open request for this. It's waiting for the verification code we sent you: "
                     "please enter it in the chat where you first asked.")
_REPEAT_RATIONALE = "An earlier request for this is still open."

_STATE_FOR_TIER = {
    Tier.AUTO: RequestState.AUTHORIZED,
    Tier.STEP_UP: RequestState.AWAITING_STEP_UP,
    Tier.APPROVAL: RequestState.AWAITING_APPROVAL,
    Tier.ESCALATE: RequestState.ESCALATED,
}


def _outcome_of(exc: BaseException) -> ExecutionResult:
    if isinstance(exc, NotSent):
        return ExecutionResult(ok=False, error=f"not_sent: {exc}")
    return ExecutionResult(ok=False, error=f"connector_error: {type(exc).__name__}", outcome_unknown=True)


def _unavailable(cause: str) -> ExecutionResult:
    return ExecutionResult(ok=False, error="fresh check unavailable", detail={"cause": cause})


def _same_write(rec: RequestRecord, said: ProviderReversal) -> bool:
    """Whether the provider is talking about this request's write. Its key only counts while we have no reference."""
    result = rec.result
    reference = (result.reference or result.detail.get("reported_reference")) if result else None
    if reference:
        return bool(reference == said.reference)
    return said.key is not None and said.key == rec.idempotency_key


NO_VERIFIED_FACTS = "no verified facts"


def _reversal_of(rec: RequestRecord) -> dict[str, Any] | None:
    return rec.result.detail.get("provider_reversal") if rec.result else None


@dataclass
class _Facts:
    used: dict[str, Any]
    supplied: dict[str, Any]
    derived: dict[str, Any] | None = None
    error: str | None = None
    trusted: bool = False  # money, and at least some of `used` is only the caller's word
    ignored: list[str] = field(default_factory=list)  # sections the caller sent that a money action may not use
    filled: list[str] = field(default_factory=list)  # sections a money action took from the caller, on trust

    @property
    def caller_only(self) -> dict[str, Any]:
        if self.derived is None or self.error:
            return {}  # nothing to combine with: a later re-check uses the provider's facts alone
        return {k: v for k, v in self.supplied.items() if k not in self.derived and k not in self.ignored}

    @property
    def disagree(self) -> bool:
        return self.derived is not None and any(
            k in self.derived and _contradicts(v, self.derived[k]) for k, v in self.supplied.items())


def _contradicts(claimed: Any, actual: Any) -> bool:
    """True if the caller claimed something the provider doesn't confirm. Leaving a fact out is fine."""
    if isinstance(claimed, dict) and isinstance(actual, dict):
        return any(k not in actual or _contradicts(v, actual[k]) for k, v in claimed.items())
    return bool(claimed != actual)


@dataclass
class DecisionOutcome:
    decision: Decision
    state: RequestState
    token: str | None
    repeat: bool = False  # `decision` points at an earlier, still open request for the same target


class Gateway:
    def __init__(
        self,
        *,
        registries: dict[str, PolicyRegistry],
        store: RequestStore,
        evidence: EvidenceStore,
        signer: TokenSigner,
        verifier: TokenVerifier,
        connectors: dict[str, Connector] | None = None,
        context_provider: ContextProvider | None = None,
        governance: GovernanceStore | None = None,
        stall_after: timedelta = timedelta(minutes=10),  # must be longer than any connector call can take
        step_up_ttl: timedelta = timedelta(hours=1),  # an unanswered verification stops holding its target
        approval_limits: Mapping[str, float] | None = None,  # first limits, until a version is stored
        reconcile_limit: float | None = None,  # above this, "it did not happen" takes two people; default: lowest limit
    ) -> None:
        if reconcile_limit is not None and not (math.isfinite(reconcile_limit) and reconcile_limit >= 0):
            raise ValueError("the reconcile limit must be zero or more")
        self.approvers = ApproverBook(lambda: self._governance, evidence, approval_limits)
        self._reconcile_limit = reconcile_limit
        self._stall_after = stall_after
        self._step_up_ttl = step_up_ttl
        self._base = registries  # policies loaded from files at startup
        self._governance = governance or InMemoryGovernanceStore()
        self._overlay: dict[str, tuple[int, PolicyRegistry]] = {}  # tenant -> (epoch, merged registry)
        self._overlay_lock = threading.Lock()
        self._store = store
        self._evidence = evidence
        self._signer = signer
        self._verifier = verifier
        self._connectors = connectors or {}
        self._context = context_provider

    # ---- kill switch -------------------------------------------------------------
    def kill(self, tenant_id: str, action: str = "*", *, by: str, reason: str) -> None:
        self._governance.set_killed(tenant_id, action, True, by)
        self._evidence.append(tenant_id, "kill_switch_on", "-", {"action": action, "by": by, "reason": reason})

    def revive(self, tenant_id: str, action: str = "*", *, by: str, reason: str) -> None:
        self._governance.set_killed(tenant_id, action, False, by)
        self._evidence.append(tenant_id, "kill_switch_off", "-", {"action": action, "by": by, "reason": reason})

    def killed(self, tenant_id: str) -> set[str]:
        return set(self._governance.state(tenant_id).killed)

    def _is_killed(self, tenant_id: str, action: str) -> bool:
        try:
            killed = self._governance.state(tenant_id).killed
        except Exception:
            return True
        return "*" in killed or action in killed

    def tenants(self) -> list[str]:
        return sorted(self._base)

    def _registry(self, tenant_id: str) -> PolicyRegistry | None:
        """File policies with published versions layered on top; reloads when another node publishes."""
        epoch = self._governance.state(tenant_id).epoch
        if epoch == 0:
            return self._base.get(tenant_id)
        with self._overlay_lock:
            cached = self._overlay.get(tenant_id)
            if cached and cached[0] == epoch:
                return cached[1]
            merged = PolicyRegistry()
            base = self._base.get(tenant_id)
            if base:
                for spec in base.actions():
                    if (p := base.get(spec.name)) is not None:
                        merged.add(p)
            for pub in self._governance.published(tenant_id):
                compiled = load_policy_text(pub.source, f"published {pub.action}@{pub.version}", published=True)
                if compiled.policy.content_hash != pub.content_hash:
                    raise GatewayError(f"stored policy {pub.action}@{pub.version} does not match its hash")
                merged.add(compiled)
            self._overlay[tenant_id] = (epoch, merged)
            return merged

    def _compiled(self, tenant_id: str, action: str) -> CompiledPolicy | None:
        registry = self._registry(tenant_id)
        return registry.get(action) if registry else None

    # ---- decide ------------------------------------------------------------------
    def _facts(self, req: DecisionRequest, compiled: CompiledPolicy | None,
               said: dict[str, Any] | None = None) -> _Facts:
        """The provider's facts win over the caller's, so a forged fact never reaches the policy.

        For an action with money at stake the caller's word isn't enough. Without facts from a provider it escalates,
        unless the tenant has no provider and has chosen to trust its callers. A provider that has nothing to say is
        never filled in from the caller, whatever the tenant chose. `said` is what the caller claims, if that isn't
        the request's context.
        """
        said = req.context if said is None else said
        try:
            derived = self._context.fresh_context(req) if self._context is not None else None
        except Exception as exc:
            return _Facts(used={}, supplied=said, error=type(exc).__name__, ignored=sorted(said))
        if compiled is None or not compiled.needs_amount:
            return _Facts(used={**said, **(derived or {})}, supplied=said, derived=derived)
        trust = self._trusts_callers(req.tenant_id)
        if derived is None and (self._context is not None or not trust):
            return _Facts(used={}, supplied=said, error=NO_VERIFIED_FACTS, ignored=sorted(said))
        extra = sorted(set(said) - set(derived or {}))
        used = {**said, **(derived or {})} if trust else dict(derived or {})
        ask = getattr(self._connectors.get(req.action), "paid_back", None)
        try:
            used = with_cumulative(used, req, compiled.action, self._store, ask)
        except Exception as exc:
            return _Facts(used={}, supplied=said, error=type(exc).__name__, ignored=sorted(said))
        if derived is not None:  # what the caller's claims are compared with
            derived = {k: v for k, v in used.items() if not trust or k in derived}
        return _Facts(used=used, supplied=said, derived=derived, trusted=trust and (derived is None or bool(extra)),
                      ignored=[] if trust else extra, filled=extra if trust else [])

    def _trusts_callers(self, tenant_id: str) -> bool:
        try:
            return self.approvers.settings(tenant_id).trust_caller_facts
        except Exception:
            return False

    def assistant_may(self, tenant_id: str, action: str) -> bool:
        """Whether the chat assistant may ask for this action. Not for one that handles money, or whose policy can't be
        read, unless the tenant's governed setting `assistant_money` allows it."""
        try:
            compiled = self._compiled(tenant_id, action)
        except Exception:
            compiled = None
        return (compiled is not None and not compiled.needs_amount) or self._assistant_money(tenant_id)

    def _assistant_money(self, tenant_id: str) -> bool:
        try:
            return self.approvers.settings(tenant_id).assistant_money
        except Exception:
            return False

    def decide(self, req: DecisionRequest, *, by_assistant: bool = False,
               claims_ignored: Collection[str] = ()) -> DecisionOutcome:
        """`by_assistant`: the chat assistant is asking. Whoever calls this sets it from the key or component that is
        asking, never from what was sent. `claims_ignored` names what the sender said that nothing here uses."""
        claims = sorted(claims_ignored)
        try:
            compiled = self._compiled(req.tenant_id, req.action)
        except Exception:
            compiled = None
        on_setting = by_assistant and (compiled is None or compiled.needs_amount)
        if on_setting and not self._assistant_money(req.tenant_id):
            self._evidence.append(req.tenant_id, "assistant_refused", req.request_id, {
                "action": req.action, "args": req.args, "channel": req.channel, "subject": req.subject,
                "requested_by": req.requested_by, "claims_ignored": claims})
            raise AssistantRefused("the assistant may not ask for this action")
        asked = {"by_assistant": by_assistant, "assistant_money_allowed": on_setting, "claims_ignored": claims}
        facts = self._facts(req, compiled)
        ahash = args_hash(req.args)

        if compiled is None:
            decision = Decision(
                tenant_id=req.tenant_id, request_id=req.request_id, action=req.action,
                risk_class=RiskClass.READ, tier=Tier.ESCALATE, policy_tier=Tier.ESCALATE,
                class_floor=Tier.AUTO, trust_floor=req.trust_floor, policy_id="none", policy_version="none",
                policy_hash="", matched_clause=None,
                rationale=f"No active policy for action '{req.action}'; escalated.",
                customer_message=GENERIC_MESSAGES[Tier.ESCALATE], args_hash=ahash,
            )
        else:
            result = compiled.evaluate(req.args, facts.used)
            floor = compiled.class_floor
            tier = combine(floor, result.tier, req.trust_floor)
            rationale = self._rationale(result.clause_id, result.reason, result.tier, floor,
                                        req.trust_floor, req.trust_signals, tier)
            if self._is_killed(req.tenant_id, req.action):
                tier = Tier.ESCALATE
                rationale += " Kill switch is on for this action; escalated."
            if facts.error:
                tier = Tier.ESCALATE
                rationale = ("Nothing verified the facts for this action; escalated."
                             if facts.error == NO_VERIFIED_FACTS
                             else "The facts for this action could not be read; escalated.")
            message = result.message if tier == Tier.AUTO and result.message else GENERIC_MESSAGES.get(tier, "")
            p = compiled.policy
            decision = Decision(
                tenant_id=req.tenant_id, request_id=req.request_id, action=req.action,
                risk_class=p.action.risk_class, tier=tier, policy_tier=result.tier, class_floor=floor,
                trust_floor=req.trust_floor, policy_id=p.id, policy_version=p.version,
                policy_hash=p.content_hash, matched_clause=None if facts.error else result.clause_id,
                rationale=rationale, customer_message=message, completion_message=result.message or "Done.",
                args_hash=ahash,
                evaluation_errors=[f"context: {facts.error}"] if facts.error else result.errors,
            )

        state = _STATE_FOR_TIER[decision.tier]
        record = RequestRecord(request=req.model_copy(update={"context": facts.used}), decision=decision, state=state,
                               caller_facts=facts.caller_only, caller_facts_trusted=facts.trusted,
                               by_assistant=by_assistant)
        target = compiled.action.exclusive_key(req.args) if compiled is not None else None
        if state in HOLDING_STATES:
            record.exclusive_key = target
        elif target and (held := self._held(req, target)) is not None:
            return self._repeat(req, decision, held, facts, asked)
        if (holder := self._create(record)) is not None:
            return self._repeat(req, decision, holder, facts, asked)
        self._evidence.append(req.tenant_id, "decision", req.request_id, {
            "decision": decision.model_dump(mode="json"),
            "args": req.args,
            "context": facts.used,  # the facts it was decided on, so the decision can be replayed exactly
            "context_supplied": facts.supplied,
            "context_derived": facts.derived,
            "context_disagrees": facts.disagree,
            "caller_facts_trusted": facts.trusted,
            "caller_facts_used": facts.filled,
            "caller_facts_ignored": facts.ignored,
            "channel": req.channel,
            "subject": req.subject,
            "trust_signals": req.trust_signals,
            **asked,
        })
        token = self._issue(decision) if state is RequestState.AUTHORIZED else None
        return DecisionOutcome(decision=decision, state=state, token=token)

    def _held(self, req: DecisionRequest, target: str) -> RequestRecord | None:
        """The same person's open request for this target. An escalated request holds nothing itself, but its sender
        should hear about the open one, which may be the very reason it escalates."""
        holder = self._store.holder(req.tenant_id, target)
        if holder is None or holder.request.subject != req.subject:
            return None
        holder = self._settle_if_stalled(holder)
        return holder if holder.state in HOLDING_STATES else None

    def _create(self, record: RequestRecord) -> RequestRecord | None:
        """Store a new request, or return the open one that already holds its target."""
        for _ in range(5):  # again if the holder turns out to be dead, or closes while we look
            holder = self._store.create(record)
            if holder is None:
                return None
            holder = self._settle_if_stalled(holder)
            if holder.state in HOLDING_STATES:
                return holder
        raise GatewayError("the target is busy; try again")

    def _repeat(self, req: DecisionRequest, decision: Decision, holder: RequestRecord,
                facts: _Facts, asked: dict[str, Any]) -> DecisionOutcome:
        holder_id = holder.request.request_id
        self._evidence.append(req.tenant_id, "repeat_refused", holder_id, {
            "action": req.action, "args": req.args, "channel": req.channel, "subject": req.subject,
            "requested_by": req.requested_by, "open_state": holder.state.value,
            "context_disagrees": facts.disagree, "caller_facts_ignored": facts.ignored,
            "caller_facts_used": facts.filled, **asked})
        waiting_for_code = holder.state is RequestState.AWAITING_STEP_UP
        return DecisionOutcome(repeat=True, state=holder.state, token=None, decision=decision.model_copy(update={
            "request_id": holder_id, "tier": Tier.ESCALATE, "matched_clause": None, "rationale": _REPEAT_RATIONALE,
            "customer_message": REPEAT_NEEDS_CODE if waiting_for_code else REPEAT_MESSAGE, "completion_message": ""}))

    @staticmethod
    def _rationale(clause_id: str | None, reason: str, policy_tier: Tier, floor: Tier,
                   trust_floor: Tier, signals: list[str], final: Tier) -> str:
        head = f"Clause {clause_id}: {reason}" if clause_id else reason
        if final == policy_tier:
            return head
        raisers = []
        if floor == final:
            raisers.append(f"risk-class floor {int(floor)}")
        if trust_floor == final:
            raisers.append(f"trust floor {int(trust_floor)}" + (f" ({', '.join(signals)})" if signals else ""))
        return f"{head} Policy alone gave tier {int(policy_tier)}; raised to {int(final)} by {' and '.join(raisers)}."

    def _issue(self, decision: Decision) -> str:
        return self._signer.issue(
            tenant_id=decision.tenant_id, request_id=decision.request_id, decision_id=decision.decision_id,
            action=decision.action, args_hash=decision.args_hash, tier=int(decision.tier),
        )

    # ---- human steps ---------------------------------------------------------------
    def confirm_step_up(self, tenant_id: str, request_id: str, *, method: str) -> str:
        rec = self._store.transition(tenant_id, request_id, {RequestState.AWAITING_STEP_UP}, RequestState.AUTHORIZED)
        self._evidence.append(tenant_id, "step_up_verified", request_id, {"method": method})
        return self._issue(rec.decision)

    def approval_problem(self, tenant_id: str, request_id: str, approver: str) -> str | None:
        """Why this person's limit doesn't cover this request, or None. The only place limits are checked."""
        try:
            cap = self.approvers.settings(tenant_id).limits.get(_person(approver))
        except Exception:  # their limit is unknown, and so is everyone else's
            return "Approval limits can't be read right now, so nobody can decide this. Try again shortly."
        if cap is None:
            return None
        amount, compiled = self._amount(self._store.get(tenant_id, request_id))
        if amount is None:
            if compiled is not None and not compiled.needs_amount:
                return None
            return "The amount can't be read, so someone without an approval limit must decide this."
        if amount > cap:
            return f"Above your approval limit of {cap:,.10g}. A senior approver must decide this."
        return None

    def needs_second_reviewer(self, tenant_id: str, request_id: str) -> bool:
        """"It did not happen" allows a second payment, so above the limit two people have to say it."""
        limit = self._reconcile_limit
        if limit is None:
            try:
                limit = min(self.approvers.settings(tenant_id).limits.values(), default=None)
            except Exception:
                return True
        if limit is None:
            return False
        amount, compiled = self._amount(self._store.get(tenant_id, request_id))
        if amount is not None:
            return amount > limit
        return compiled is None or compiled.needs_amount \
            or compiled.action.risk_class not in {RiskClass.READ, RiskClass.REVERSIBLE}

    def break_glass_problem(self, tenant_id: str, request_id: str, reviewer: str) -> str | None:
        """Why this person can't say "it did not happen" alone, or None. Only the tenant's break-glass approver can,
        and only while no other known reviewer could confirm it."""
        try:
            named = self.approvers.settings(tenant_id).break_glass
            known = self.approvers.reviewers(tenant_id)
        except Exception:
            return "The break-glass settings can't be read right now. Try again shortly."
        me = _person(reviewer)
        if not named or named != me:
            return "You aren't this company's break-glass approver."
        if me not in known:  # then nobody told us who the reviewers are, and there may well be a second one
            return "The list of reviewers isn't known here, so a second person has to confirm."
        requester = _person(self._store.get(tenant_id, request_id).request.requested_by or "")
        others = sorted(p for p in known - {me, requester} if self.approval_problem(tenant_id, request_id, p) is None)
        if others:
            return f"{others[0]} can confirm this, so break-glass isn't allowed."
        return None

    def _amount(self, rec: RequestRecord) -> tuple[float | None, CompiledPolicy | None]:
        try:
            compiled = self._compiled(rec.request.tenant_id, rec.request.action)
        except Exception:  # policies can't be read, so neither can the amount
            compiled = None
        return (compiled.action.rupees(rec.request.args) if compiled is not None else None), compiled

    def approve(self, tenant_id: str, request_id: str, *, approver: str, reason: str) -> str:
        if not approver or not reason.strip():
            raise GatewayError("approval needs a named approver and a reason")
        current = self._store.get(tenant_id, request_id)
        if current.request.requested_by and _person(current.request.requested_by) == _person(approver):
            raise GatewayError("you made this request, so someone else has to approve it")
        if current.state is RequestState.AWAITING_APPROVAL \
                and (why := self.approval_problem(tenant_id, request_id, approver)):
            self._evidence.append(tenant_id, "approval_refused", request_id, {
                "approver": approver, "reason": reason, "why": why, "amount": self._amount(current)[0]})
            raise ApprovalRefused(why)
        rec = self._store.transition(tenant_id, request_id, {RequestState.AWAITING_APPROVAL},
                                     RequestState.AUTHORIZED, approver=approver, approval_reason=reason)
        self._evidence.append(tenant_id, "approved", request_id, {"approver": approver, "reason": reason})
        return self._issue(rec.decision)

    def reject(self, tenant_id: str, request_id: str, *, approver: str, reason: str) -> None:
        if not approver or not reason.strip():
            raise GatewayError("rejection needs a named approver and a reason")
        self._store.transition(tenant_id, request_id,
                               {RequestState.AWAITING_APPROVAL, RequestState.ESCALATED, RequestState.AWAITING_STEP_UP},
                               RequestState.REJECTED, approver=approver, approval_reason=reason)
        self._evidence.append(tenant_id, "rejected", request_id, {"approver": approver, "reason": reason})

    # ---- execute -------------------------------------------------------------------
    # Sync and async execution share _begin and _complete; only the connector call
    # differs. There is exactly one set of checks guarding every write.

    def execute(self, tenant_id: str, request_id: str, *, token: str, idempotency_key: str,
                connector: Connector | None = None) -> ExecutionResult:
        started = self._begin(tenant_id, request_id, token, idempotency_key, getattr(connector, "reported", None))
        if isinstance(started, ExecutionResult):
            return started
        rec = started
        conn = connector or self._connectors.get(rec.decision.action)
        if conn is None:
            return self._finish(rec, RequestState.FAILED, idempotency_key,
                                ExecutionResult(ok=False, error="no_connector"), "execution")
        try:
            result = conn.execute(rec.decision.action, rec.request.args, idempotency_key)
        except BaseException as exc:  # also interrupts: the call may have gone through
            result = self._complete(rec, idempotency_key, _outcome_of(exc))
            if not isinstance(exc, Exception):
                raise
            return result
        return self._complete(rec, idempotency_key, result)

    async def execute_async(self, tenant_id: str, request_id: str, *, token: str, idempotency_key: str,
                            connector: AsyncConnector) -> ExecutionResult:
        started = self._begin(tenant_id, request_id, token, idempotency_key)
        if isinstance(started, ExecutionResult):
            return started
        rec = started
        try:
            result = await connector.execute(rec.decision.action, rec.request.args, idempotency_key)
        except BaseException as exc:  # also cancellation: the call may have gone through
            result = self._complete(rec, idempotency_key, _outcome_of(exc))
            if not isinstance(exc, Exception):
                raise
            return result
        return self._complete(rec, idempotency_key, result)

    def _begin(self, tenant_id: str, request_id: str, token: str, idempotency_key: str,
               reported: ExecutionResult | None = None) -> RequestRecord | ExecutionResult:
        """All pre-write checks. Returns the record to execute, or a final result. `reported`: the caller already ran
        it. If a check fails then, it is too late to block, so a person looks at it and it still counts."""
        if not idempotency_key:
            raise GatewayError("idempotency key is required")
        prior = self._store.get_idempotent(tenant_id, idempotency_key)
        if prior is not None:
            prior_request, prior_result = prior
            if prior_request != request_id:
                raise GatewayError("idempotency key was already used for a different request")
            return self._store.get(tenant_id, request_id).result or prior_result  # a person may have settled it since

        rec = self._store.get(tenant_id, request_id)
        if rec.idempotency_key == idempotency_key:  # a retry whose first attempt was cut short
            if rec.state is RequestState.EXECUTING:
                rec = self._settle_if_stalled(rec)
            if rec.result is None:
                raise InvalidTransition(f"request {request_id} is still executing")
            return rec.result
        try:
            self._verifier.verify_and_consume(token, tenant_id=tenant_id, request_id=request_id,
                                              action=rec.decision.action, args_hash=rec.decision.args_hash)
        except TokenError as exc:
            self._evidence.append(tenant_id, "token_rejected", request_id, {"reason": str(exc)})
            raise

        rec = self._store.transition(tenant_id, request_id, {RequestState.AUTHORIZED}, RequestState.EXECUTING,
                                     idempotency_key=idempotency_key)
        try:
            blocked = self._precheck(rec)
            if blocked is None:  # last step before the connector; also fails if recovery has given up on this attempt
                return self._store.transition(tenant_id, request_id, {RequestState.EXECUTING}, RequestState.EXECUTING,
                                              connector_called_at=utcnow())
        except BaseException as exc:
            blocked = _unavailable(type(exc).__name__)
            if not isinstance(exc, Exception):
                self._finish(rec, RequestState.BLOCKED, idempotency_key, blocked, "blocked")
                raise
        if reported is not None and (reported.ok or reported.outcome_unknown):
            return self._finish(rec, RequestState.NEEDS_RECONCILIATION, idempotency_key, ExecutionResult(
                ok=False, outcome_unknown=True, error=f"reported as done, but the check failed: {blocked.error}",
                detail={**blocked.detail, "reported_reference": reported.reference}), "execution")
        return self._finish(rec, RequestState.BLOCKED, idempotency_key, blocked, "blocked")

    def _precheck(self, rec: RequestRecord) -> ExecutionResult | None:
        """A reason not to run after all, or None. Raising blocks the request too."""
        if self._is_killed(rec.request.tenant_id, rec.decision.action):
            return ExecutionResult(ok=False, error="kill_switch")
        req, compiled = rec.request, self._compiled(rec.request.tenant_id, rec.decision.action)
        if compiled is None and rec.decision.risk_class in MONEY_CLASSES:
            return _unavailable("no active policy")
        if rec.by_assistant and not self.assistant_may(req.tenant_id, rec.decision.action):
            return ExecutionResult(ok=False, error="assistant_money_off")  # turned off since it was decided
        # `request.context` holds the facts it was decided on: only without a provider are they all the caller's.
        said = req.context if self._context is None else rec.caller_facts
        facts = self._facts(req, compiled, said)
        if facts.error:
            return _unavailable(facts.error)
        if facts.derived is None and not facts.trusted:
            return None
        again = self.recheck(req, facts.used)
        if again <= rec.decision.tier:
            return None
        return ExecutionResult(ok=False, error="state_changed", detail={
            "authorized_tier": int(rec.decision.tier), "fresh_tier": int(again)})

    def _complete(self, rec: RequestRecord, key: str, result: ExecutionResult) -> ExecutionResult:
        state = (RequestState.NEEDS_RECONCILIATION if result.outcome_unknown
                 else RequestState.EXECUTED if result.ok else RequestState.FAILED)
        return self._finish(rec, state, key, result, "execution")

    # ---- recovery ------------------------------------------------------------------
    def recover_stalled(self, tenant_id: str) -> list[RequestRecord]:
        """Settle requests nobody will finish. Never calls a connector; safe to run any time, on any server."""
        out = []
        for state in (RequestState.EXECUTING, RequestState.AUTHORIZED, RequestState.AWAITING_STEP_UP):
            settled = [self._settle_if_stalled(r) for r in self._store.list(tenant_id, {state}, limit=1000)]
            out += [r for r in settled if r.state is not state]
        return out

    def _close_idle(self, rec: RequestRecord, state: RequestState, result: ExecutionResult, kind: str) -> None:
        tenant_id, request_id = rec.request.tenant_id, rec.request.request_id
        try:
            self._store.transition(tenant_id, request_id, {rec.state}, state, result=result)
        except InvalidTransition:
            return  # the customer or a server moved it on just in time
        self._evidence.append(tenant_id, kind, request_id, {
            "state": state.value, "result": result.model_dump(mode="json"), "idempotency_key": ""})

    def _settle_if_stalled(self, rec: RequestRecord) -> RequestRecord:
        idle = utcnow() - rec.updated_at
        key = rec.idempotency_key or ""
        if rec.state is RequestState.AWAITING_STEP_UP and idle >= self._step_up_ttl:
            self._close_idle(rec, RequestState.BLOCKED, ExecutionResult(ok=False, error="verification expired"),
                             "blocked")
        elif rec.state is RequestState.AUTHORIZED and rec.exclusive_key \
                and idle >= timedelta(seconds=self._signer.ttl_seconds + 60):
            # The token has expired, so the gateway will never run it. But a caller that executes on its own side
            # and reports back may have run it without reporting, so a person has to look.
            self._close_idle(rec, RequestState.NEEDS_RECONCILIATION,
                             ExecutionResult(ok=False, error="authorized but never reported", outcome_unknown=True),
                             "execution")
        elif rec.state is not RequestState.EXECUTING or idle < self._stall_after:
            return rec  # not ours to settle, or probably still running
        elif key and rec.connector_called_at is None:
            self._finish(rec, RequestState.BLOCKED, key, _unavailable("interrupted"), "blocked")
        else:  # called, or a record from before calls were marked: it may have gone through
            self._finish(rec, RequestState.NEEDS_RECONCILIATION, key,
                         ExecutionResult(ok=False, error="interrupted", outcome_unknown=True), "execution")
        return self._store.get(rec.request.tenant_id, rec.request.request_id)

    # ---- reconciliation ------------------------------------------------------------
    def check_provider(self, tenant_id: str, request_id: str, *, by: str) -> ProviderCheck | None:
        """Ask the provider whether an unclear attempt happened. None: this connector can't be asked."""
        found = self._ask_provider(self._store.get(tenant_id, request_id))
        if found is not None:
            self._evidence.append(tenant_id, "provider_checked", request_id, {"by": by, **found.model_dump()})
        return found

    def _ask_provider(self, rec: RequestRecord) -> ProviderCheck | None:
        ask = getattr(self._connectors.get(rec.decision.action), "check", None)
        if ask is None or not rec.idempotency_key:
            return None
        try:
            found: ProviderCheck | None = ask(rec.decision.action, rec.request.args, rec.idempotency_key)
            return found
        except Exception as exc:
            return ProviderCheck(found=None, detail=f"check failed: {type(exc).__name__}")

    def suggest_outcomes(self, tenant_id: str) -> list[RequestRecord]:
        """Where the provider's settlement window has passed and it has no record of an unclear attempt, suggest "it did
        not happen". Only a hint: the request stays open, it doesn't count as anyone's opinion, and `reconcile` asks
        the provider again and applies every rule. Reads from providers, never writes to them."""
        now, out = utcnow(), []
        for rec in self._store.list(tenant_id, {RequestState.NEEDS_RECONCILIATION}, limit=1000):
            called = rec.connector_called_at or rec.updated_at
            window = getattr(self._connectors.get(rec.decision.action), "settlement_window", SETTLEMENT_WINDOW)
            if rec.suggested_at or now - called < window or _reversal_of(rec) \
                    or (rec.provider_asked_at and now - rec.provider_asked_at < ASK_AGAIN_AFTER):
                continue
            check = self._ask_provider(rec)
            if check is None:
                continue
            seen: dict[str, Any] = {"provider_asked_at": now, "connector_called_at": called}
            if check.found is False:
                seen["suggested_at"] = now
                self._evidence.append(tenant_id, "reconcile_suggested", rec.request.request_id, {
                    "happened": False, "window_hours": window.total_seconds() / 3600, **check.model_dump()})
            with contextlib.suppress(InvalidTransition):  # someone closed it meanwhile
                after = self._store.transition(tenant_id, rec.request.request_id, {RequestState.NEEDS_RECONCILIATION},
                                               RequestState.NEEDS_RECONCILIATION, **seen)
                out += [after] if after.suggested_at else []
        return out

    def reconcile(self, tenant_id: str, request_id: str, *, happened: bool, reviewer: str, reason: str,
                  reference: str | None = None, break_glass: bool = False) -> RequestRecord:
        """A person records what really happened to a request whose outcome was unknown.

        The provider is asked again here, whatever the reviewer saw, and a contradiction is refused. "It did not
        happen" frees the target for a new request, so the reviewer's approval limit has to cover the amount. It also
        takes a second person above the reconcile limit, or when the provider should have been able to answer and
        couldn't. Until then the request stays as it is. `break_glass` closes it without that second person, if
        `break_glass_problem` allows it; everything else still applies.
        """
        reason, reference = reason.strip(), (reference or "").strip()
        rec = self._store.get(tenant_id, request_id)
        if rec.state is not RequestState.NEEDS_RECONCILIATION:
            raise InvalidTransition(f"request {request_id} is {rec.state.value}; there is nothing to reconcile")
        if not reviewer or not reason:
            raise GatewayError("closing this needs a named reviewer and a reason")
        said = {"happened": happened, "reviewer": reviewer, "reason": reason, "reference": reference or None}

        def refuse(why: str, kind: type[GatewayError] = GatewayError) -> GatewayError:
            self._evidence.append(tenant_id, "reconcile_refused", request_id, {**said, "why": why})
            return kind(why)

        if rec.request.requested_by and _person(rec.request.requested_by) == _person(reviewer):
            raise refuse("you made this request, so someone else has to close it")
        if break_glass and happened:
            raise GatewayError("break-glass is only for recording that it did not happen")
        if not happened and (over := self.approval_problem(tenant_id, request_id, reviewer)):
            raise refuse(over, ApprovalRefused)
        if happened and not reference:
            raise GatewayError("give the provider's reference for it")
        check = self.check_provider(tenant_id, request_id, by=reviewer)
        if check is not None and check.found is not None:
            if check.found != happened:
                raise refuse("the provider says it did happen" if check.found else "the provider has no record of it")
            if happened and check.reference and check.reference != reference:
                raise refuse("the provider has a different reference for it")
        no_answer = check is not None and check.found is None
        if not happened and (no_answer or self.needs_second_reviewer(tenant_id, request_id)):
            mine = rec.reconcile_first_by is not None and _person(rec.reconcile_first_by) == _person(reviewer)
            alone = break_glass and (mine or rec.reconcile_first_by is None)
            if alone and (problem := self.break_glass_problem(tenant_id, request_id, reviewer)):
                raise refuse(problem, ApprovalRefused)
            if mine and not alone:
                raise GatewayError("you already recorded this; a second person has to confirm it")
            if rec.reconcile_first_by is None and not alone:
                self._evidence.append(tenant_id, "reconcile_proposed", request_id, said)
                return self._store.transition(tenant_id, request_id, {RequestState.NEEDS_RECONCILIATION},
                                              RequestState.NEEDS_RECONCILIATION, reconcile_first_by=reviewer,
                                              reconcile_first_reason=reason)
            if alone:
                said["break_glass"] = True
                self._evidence.append(tenant_id, "break_glass_used", request_id, {
                    "action": rec.decision.action, "reviewer": reviewer, "reason": reason,
                    "amount": self._amount(rec)[0], "provider_answered": check is not None and not no_answer})
            else:
                said["first_reviewer"] = rec.reconcile_first_by
        result = (ExecutionResult(ok=True, reference=reference, detail={"reconciled_by": reviewer}) if happened
                  else ExecutionResult(ok=False, error="did not happen", detail={"reconciled_by": reviewer}))
        state = RequestState.EXECUTED if happened else RequestState.FAILED
        self._evidence.append(tenant_id, "reconciled", request_id, {
            **said, "state": state.value, "result": result.model_dump(mode="json")})
        try:
            return self._store.transition(tenant_id, request_id, {RequestState.NEEDS_RECONCILIATION}, state,
                                          result=result)
        except InvalidTransition as exc:
            raise refuse("someone else closed this first") from exc

    # ---- undone by the provider ----------------------------------------------------
    def provider_reversed(self, tenant_id: str, action: str, said: ProviderReversal) -> RequestRecord | None:
        """A signed event from the provider says that a write failed after it had gone through. `said.proof` is the
        hash of that event; checking its signature is the caller's job, and no API route may lead here from one of
        our own callers. Returns the request it was about, or None if there isn't one. Safe to repeat."""
        if not said.proof:
            raise GatewayError("a provider's event needs its hash as proof")
        compiled = self._compiled(tenant_id, action)
        spec = compiled.action if compiled else None
        target = spec.cumulative.target if spec and spec.cumulative else spec.exclusive_on[0] \
            if spec and spec.exclusive_on else None
        states = {RequestState.EXECUTING, RequestState.EXECUTED, RequestState.NEEDS_RECONCILIATION,
                  RequestState.REVERSED_BY_PROVIDER}
        found = self._store.for_target(tenant_id, action, target, said.target, states) if target else []
        rec = next((r for r in found if _same_write(r, said)), None)
        if rec is None:
            self._evidence.append(tenant_id, "provider_reversal_unmatched", "-", {
                "action": action, "source": "signed_event", **said.model_dump()})
            return None
        return self._reverse(rec, said, "signed_event")

    def confirm_reversal(self, tenant_id: str, request_id: str) -> RequestRecord | None:
        """Ask the provider whether this request's write failed after it had gone through, and record it if so.
        None: the provider says no, or can't be asked. Raises when it doesn't answer."""
        rec = self._store.get(tenant_id, request_id)
        if rec.state not in {RequestState.EXECUTED, RequestState.NEEDS_RECONCILIATION}:
            raise InvalidTransition(f"request {request_id} is {rec.state.value}; there is nothing to reverse")
        ask = getattr(self._connectors.get(rec.decision.action), "reversal", None)
        if ask is None:
            return None
        said: ProviderReversal | None = ask(rec.decision.action, rec.request.args, rec.idempotency_key,
                                            rec.result.reference if rec.result else None)
        if said is None or not _same_write(rec, said):
            return None
        return self._reverse(rec, said, "status_lookup")

    def _reverse(self, rec: RequestRecord, said: ProviderReversal, source: str) -> RequestRecord:
        tenant_id, request_id = rec.request.tenant_id, rec.request.request_id
        if rec.state is RequestState.EXECUTING:
            rec = self._settle_if_stalled(rec)
            if rec.state is RequestState.EXECUTING:
                raise StillExecuting(f"request {request_id} is still executing")
        if rec.state is RequestState.REVERSED_BY_PROVIDER:
            return rec
        news = {"source": source, **said.model_dump(), "from_state": rec.state.value}
        if _reversal_of(rec):  # an earlier one didn't add up, so this stays with a person
            self._evidence.append(tenant_id, "provider_reversal_repeated", request_id, news)
            return rec
        compiled = self._compiled(tenant_id, rec.decision.action)
        arg = compiled.action.amount_arg if compiled else None
        ours = rec.request.args.get(arg) if arg else None
        same = said.amount is not None and ours is not None and hundredths(said.amount) == hundredths(ours)
        state = RequestState.REVERSED_BY_PROVIDER if same else RequestState.NEEDS_RECONCILIATION
        self._evidence.append(tenant_id, "provider_reversed" if same else "provider_reversal_mismatch", request_id, {
            **news, "our_amount": ours, "state": state.value})
        detail = {**(rec.result.detail if rec.result else {}), "provider_reversal": {"source": source,
                                                                                     **said.model_dump()}}
        updates: dict[str, Any] = {  # what people said or were told before was about another question
            "reconcile_first_by": None, "reconcile_first_reason": None, "suggested_at": None,
            "result": ExecutionResult(ok=False, reference=said.reference, outcome_unknown=not same, detail=detail,
                                      error="reversed by the provider" if same
                                      else "the provider reversed a different amount")}
        try:
            return self._store.transition(tenant_id, request_id, {rec.state}, state, **updates)
        except TargetTaken:  # a later request is open on the same target; this one only has to be looked at
            return self._store.transition(tenant_id, request_id, {rec.state}, state, exclusive_key=None, **updates)

    def recheck(self, req: DecisionRequest, fresh_context: dict[str, Any]) -> Tier:
        try:
            compiled = self._compiled(req.tenant_id, req.action)
        except Exception:
            return Tier.ESCALATE
        if compiled is None:
            return Tier.ESCALATE
        result = compiled.evaluate(req.args, fresh_context)
        return combine(compiled.class_floor, result.tier, req.trust_floor)

    def _finish(self, rec: RequestRecord, state: RequestState, key: str, result: ExecutionResult,
                kind: str) -> ExecutionResult:
        tenant_id, request_id = rec.request.tenant_id, rec.request.request_id
        try:  # evidence first, so no request can look finished without it
            self._evidence.append(tenant_id, kind, request_id, {
                "state": state.value, "result": result.model_dump(mode="json"), "idempotency_key": key,
            })
        except Exception as exc:  # the request must still end; an unproven execution goes to a person
            result = result.model_copy(update={"detail": {**result.detail, "evidence_error": type(exc).__name__}})
            if state is RequestState.EXECUTED:
                state = RequestState.NEEDS_RECONCILIATION
        try:
            self._store.transition(tenant_id, request_id, {RequestState.EXECUTING}, state, result=result)
        except InvalidTransition:  # recovery settled it first: its outcome stands, this one is in the evidence
            recorded = self._store.get(tenant_id, request_id).result
            if recorded is None:
                raise
            return recorded
        if key:
            with contextlib.suppress(Exception):  # the request record holds the key and the result as well
                self._store.put_idempotent(tenant_id, key, request_id, result)
        return result

    def list_requests(self, tenant_id: str, states: set[RequestState] | None = None,
                      limit: int = 200) -> list[RequestRecord]:
        return self._store.list(tenant_id, states, limit)

    # ---- policies ------------------------------------------------------------------
    def policy(self, tenant_id: str, action: str) -> CompiledPolicy | None:
        return self._compiled(tenant_id, action)

    def policies(self, tenant_id: str) -> list[CompiledPolicy]:
        registry = self._registry(tenant_id)
        return [p for a in registry.actions() if (p := registry.get(a.name))] if registry else []

    def policy_history(self, tenant_id: str, action: str) -> list[dict[str, Any]]:
        """What was published for an action, by whom and which clauses changed, oldest first (from evidence)."""
        payloads = self._evidence.payloads(tenant_id)
        return [payloads[r.seq] for r in self._evidence.records(tenant_id)
                if r.kind == "policy_published" and r.seq in payloads and payloads[r.seq].get("action") == action]

    def break_glass_uses(self, tenant_id: str) -> list[dict[str, Any]]:
        """Every time someone closed a request alone, newest first (from evidence)."""
        payloads = self._evidence.payloads(tenant_id)
        return [{"request_id": r.request_id, "ts": r.ts, **payloads.get(r.seq, {})}
                for r in reversed(self._evidence.records(tenant_id)) if r.kind == "break_glass_used"]

    def publish_policy(self, tenant_id: str, candidate: CompiledPolicy, *, proposer: str, approver: str,
                       reason: str, replay_summary: str) -> None:
        """Swap in a new policy version. Two different people, a reason and a replay are required."""
        if not proposer or not approver or proposer == approver:
            raise GatewayError("publishing a policy needs a second person to approve it")
        if not reason.strip() or not replay_summary.strip():
            raise GatewayError("publishing a policy needs a reason and a replay report")
        errors = [i.message for i in candidate.issues if i.severity == "error"]
        if errors:
            raise GatewayError("policy fails its static checks: " + "; ".join(errors))
        current = self.policy(tenant_id, candidate.action.name)
        if current and current.policy.content_hash == candidate.policy.content_hash:
            raise GatewayError("candidate is identical to the active policy")
        if current and current.policy.version == candidate.policy.version:
            raise GatewayError(f"bump the version: {current.policy.version} is already active")
        if current and current.action.cumulative and not candidate.action.cumulative:
            raise GatewayError("this version no longer adds up earlier amounts: keep the action's `cumulative` setting")
        p = candidate.policy
        source = candidate.source or ""
        if not source.strip():
            raise GatewayError("publishing needs the policy text so every instance can load it")
        self._governance.publish(tenant_id, PublishedPolicy(p.action.name, p.version, p.content_hash, source,
                                                            approver))
        before = {c.id for c in current.policy.clauses} if current else set()
        after = {c.id for c in p.clauses}
        self._evidence.append(tenant_id, "policy_published", "-", {
            "clauses_added": sorted(after - before), "clauses_removed": sorted(before - after),
            "policy_id": p.id, "version": p.version, "hash": p.content_hash, "action": p.action.name,
            "previous_version": current.policy.version if current else None,
            "previous_hash": current.policy.content_hash if current else None,
            "proposer": proposer, "approver": approver, "reason": reason, "replay": replay_summary,
        })

    def get(self, tenant_id: str, request_id: str) -> RequestRecord:
        return self._store.get(tenant_id, request_id)

    def record(self, tenant_id: str, kind: str, request_id: str, payload: dict[str, Any]) -> None:
        """Append an evidence record for something that is not a governed write (e.g. a read)."""
        self._evidence.append(tenant_id, kind, request_id, payload)

"""Keep checking after a slice has earned autonomy.

Automatic decisions made under an earned-autonomy clause (DR-A-*, DJ-A-*) are sampled into a post-review
queue: a share of all of them, plus every one above an amount. A person says whether they would have done the
same, with the same error directions as shadow mode.

One costly error since the promotion, or agreement below the threshold over the latest reviews, raises an
alarm: a proposal to withdraw the clause is opened (replayed; another admin has to publish it). Nothing is
published automatically. With `kill_on_alarm` the action's kill switch is also turned on.

Whoever proposed or approved the promotion can't review its cases: they would be marking their own work.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .autonomy import COSTLY, EARNED_PREFIXES, SliceStats, demotion_candidate, slices
from .models import Action, Case
from .store import AuditRecord, AuditSample

if TYPE_CHECKING:
    from .service import DisputeService

MONITOR = "autonomy-monitor"
# (tenant, action, candidate policy text, note, person whose review raised the alarm) -> proposal id
ProposeWithdrawal = Callable[[str, str, str, str, str], str]


class AuditError(Exception):
    pass


@dataclass(frozen=True)
class AuditConfig:
    share: float = 0.05  # of automatic decisions
    always_above_paise: int | None = 1_000_000  # every automatic decision above Rs 10,000; None = share only
    window: int = 100  # latest reviews that count towards agreement
    min_reviews: int = 20  # before agreement can raise an alarm; a costly error always does
    min_agreement: float = 0.99
    kill_on_alarm: bool = False

    def __post_init__(self) -> None:
        if not 0.0 <= self.share <= 1.0:
            raise ValueError("audit share must be between 0 and 1")
        if not 1 <= self.min_reviews <= self.window:
            raise ValueError("min_reviews must be between 1 and window")


@dataclass
class ClauseHealth:
    clause: str
    action: str
    reviewed: int
    agreement: float
    costly_errors: int
    alarm: str | None = None
    errors: dict[str, int] = field(default_factory=dict)


def in_share(request_id: str, share: float) -> bool:
    """Evenly spread and repeatable. Request ids are random and issued by the server, so nobody can steer it."""
    return int.from_bytes(hashlib.sha256(request_id.encode()).digest()[:8], "big") < share * 2**64


class AutonomyAudit:
    def __init__(self, service: DisputeService, config: AuditConfig | None = None) -> None:
        self._svc = service
        self.config = config or AuditConfig()
        self.propose_withdrawal: ProposeWithdrawal | None = None  # set by the workspace, which owns proposals

    # ---- sampling ---------------------------------------------------------------------------
    def consider(self, case: Case, *, request_id: str, action: str, clause: str | None) -> AuditSample | None:
        """Called for every automatic decision, before it runs: no record of the sample, no execution."""
        if clause is None or not clause.startswith(EARNED_PREFIXES):
            return None
        above = self.config.always_above_paise
        if above is not None and (case.amount_paise or 0) > above:
            because = "amount"
        elif in_share(request_id, self.config.share):
            because = "share"
        else:
            return None
        sample = AuditSample(
            request_id=request_id, case_id=case.case_id, rail=case.rail.value, scenario=case.scenario.value,
            band=case.amount_band, amount_paise=case.amount_paise, recommended=action, clause=clause,
            promotion=self._promotion(action, clause)[0], because=because, at=self._svc.clock().isoformat())
        self._svc.store.add_audit_sample(self._svc.tenant_id, sample)
        return sample

    def queue(self) -> list[AuditSample]:
        """Sampled decisions that ran and that nobody has reviewed yet, oldest first."""
        from verita_gateway import RequestState

        t, store = self._svc.tenant_id, self._svc.store
        reviewed = {r.request_id for r in store.audits(t)}
        return [s for s in store.audit_samples(t) if s.request_id not in reviewed
                and self._svc.gateway.get(t, s.request_id).state
                in {RequestState.EXECUTED, RequestState.REVERSED_BY_PROVIDER}]

    # ---- reviewing --------------------------------------------------------------------------
    def _promotion(self, action: str, clause: str) -> tuple[str, set[str]]:
        """(policy version that introduced the clause, the people who proposed and approved it)."""
        people: set[str] = set()
        for entry in reversed(self._svc.gateway.policy_history(self._svc.tenant_id, action)):
            involved = {str(entry["proposer"]), str(entry["approver"])}
            if "clauses_added" not in entry:
                people |= involved  # recorded before additions were tracked: assume they were involved
            elif clause in entry["clauses_added"]:
                return str(entry["version"]), people | involved
        return "file", people

    def barred(self, sample: AuditSample, person: str) -> bool:
        return person in self._promotion(sample.recommended, sample.clause)[1]

    def review(self, request_id: str, *, by: str, agree: bool, alternative: Action | None = None,
               reason: str) -> AuditRecord:
        t = self._svc.tenant_id
        sample = next((s for s in self.queue() if s.request_id == request_id), None)
        if sample is None:
            raise AuditError("this decision isn't waiting for a review")
        if not by or not reason.strip():
            raise AuditError("give a reason")
        if self.barred(sample, by):
            raise AuditError("you proposed or approved this autonomy, so someone else has to review its cases")
        if not agree and (alternative is None or alternative.value == sample.recommended):
            raise AuditError("pick what should have happened instead")
        decided = sample.recommended if agree or alternative is None else alternative.value
        record = AuditRecord(**sample.model_dump(exclude={"at"}), decided=decided, decided_by=by, reason=reason,
                             at=self._svc.clock().isoformat())
        if not self._svc.store.add_audit(t, record):
            raise AuditError("someone else has just reviewed this decision")
        self._svc.gateway.record(t, "autonomy_reviewed", request_id, {
            "clause": record.clause, "case_id": record.case_id, "agreed": record.agreed, "error": record.error,
            "by": by, "reason": reason})
        self._react(record)
        return record

    # ---- watching ---------------------------------------------------------------------------
    def stats(self) -> list[SliceStats]:
        return slices(list(self._svc.store.audits(self._svc.tenant_id)))

    def health(self, action: str, clause: str) -> ClauseHealth:
        """Reviews since the clause was last introduced; a re-earned clause starts clean."""
        promotion = self._promotion(action, clause)[0]
        records = [r for r in self._svc.store.audits(self._svc.tenant_id)
                   if r.clause == clause and r.promotion == promotion]
        recent = records[-self.config.window:]
        agreement = sum(r.agreed for r in recent) / len(recent) if recent else 1.0
        costly = sum(1 for r in records if r.error == COSTLY.get(action))
        h = ClauseHealth(clause, action, len(records), agreement, costly)
        for r in records:
            if r.error:
                h.errors[r.error] = h.errors.get(r.error, 0) + 1
        if costly:
            h.alarm = f"{costly} costly error(s) found after promotion"
        elif len(recent) >= self.config.min_reviews and agreement < self.config.min_agreement:
            h.alarm = (f"agreement {agreement:.1%} over the last {len(recent)} reviews is below "
                       f"{self.config.min_agreement:.0%}")
        return h

    def running(self) -> list[ClauseHealth]:
        """Every earned-autonomy clause that is active now."""
        return [self.health(p.action.name, c.id) for p in self._svc.gateway.policies(self._svc.tenant_id)
                for c in p.policy.clauses if c.id.startswith(EARNED_PREFIXES)]

    def _react(self, record: AuditRecord) -> None:
        t, gw, action = self._svc.tenant_id, self._svc.gateway, record.recommended
        policy = gw.policy(t, action)
        if policy is None or record.clause not in {c.id for c in policy.policy.clauses}:
            return  # already withdrawn
        health = self.health(action, record.clause)
        if health.alarm is None:
            return
        outcome: dict[str, Any] = {"clause": record.clause, "action": action, "alarm": health.alarm,
                                   "raised_by_review_of": record.request_id, "kill_switch": False}
        if self.config.kill_on_alarm:  # first: it must not depend on the proposal going through
            if action not in gw.killed(t):
                gw.kill(t, action, by=MONITOR, reason=f"{record.clause}: {health.alarm}")
            outcome["kill_switch"] = True
        try:
            if self.propose_withdrawal is None:
                outcome["proposal"], outcome["error"] = None, "no proposal book connected"
            else:
                note = (f"Opened automatically by the {MONITOR}: {health.alarm}. Withdraw earned autonomy "
                        f"{record.clause}, back to shadow mode for this slice.")
                outcome["proposal"] = self.propose_withdrawal(
                    t, action, demotion_candidate(policy.source or "", record.clause), note, record.decided_by)
        except Exception as exc:  # the review stands and the banner stays up; people can still withdraw by hand
            outcome["proposal"], outcome["error"] = None, type(exc).__name__
        gw.record(t, "autonomy_alarm", record.request_id, outcome)

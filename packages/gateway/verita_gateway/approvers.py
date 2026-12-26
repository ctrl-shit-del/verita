"""Who may approve how much, and whose word counts: versioned per tenant, changed by two people, never cached.

Limits live in the governance store beside the published policies, so a change applies on every server at once.
Limits from configuration are only the first version; once a version is stored, configuration is ignored.
"""

from __future__ import annotations

import math
import secrets
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .evidence import EvidenceStore

if TYPE_CHECKING:
    from .governance import GovernanceStore

SEEN_FOR = timedelta(days=30)  # someone who signed in this recently still counts as a reviewer


SWITCHES = {"trust_caller_facts": "cf", "assistant_money": "am"}  # on/off settings -> prefix of a proposal's id


class ApproverError(ValueError):
    pass


def person(principal: str) -> str:
    """Identity providers don't agree on the case of an email address; Maya@x and maya@x are one person."""
    return principal.strip().casefold()


def clean_limits(limits: Mapping[str, float]) -> dict[str, float]:
    out = {person(who): float(cap) for who, cap in limits.items()}
    if not all(who and math.isfinite(cap) and cap >= 0 for who, cap in out.items()):
        raise ApproverError("approval limits must be zero or more, each for a named person")
    return out


@dataclass(frozen=True)
class ApproverSettings:
    version: int = 0
    limits: Mapping[str, float] = field(default_factory=dict)  # person -> most rupees they may approve; absent = any
    break_glass: str | None = None  # may close "it did not happen" alone when nobody else could confirm it
    trust_caller_facts: bool = False  # decide money actions on the caller's facts when no facts provider is set up
    assistant_money: bool = False  # let the chat assistant ask for money actions; the usual tiers still decide them


@dataclass(frozen=True)
class ApproverProposal:
    id: str
    person: str
    limit: float | None  # None: no limit
    previous: float | None
    proposer: str
    note: str
    created_at: str
    status: str = "open"  # open | published | withdrawn
    decided_by: str | None = None
    decided_reason: str | None = None
    # limit | break_glass (then `person` is the new one, or empty to turn it off) | one of SWITCHES
    kind: str = "limit"
    previous_person: str | None = None
    enabled: bool | None = None  # a switch: the new value; the previous one is its opposite

    @property
    def raises(self) -> bool:
        """Whether this gives `person` more power, so they can't be the one to publish it."""
        if self.kind == "break_glass":
            return bool(self.person)
        return self.previous is not None and (self.limit is None or self.limit > self.previous)


class ApproverBook:
    def __init__(self, store: Callable[[], GovernanceStore], evidence: EvidenceStore,
                 seed: Mapping[str, float] | None = None) -> None:
        self._store, self._evidence = store, evidence
        self._default_seed = clean_limits(seed or {})
        self._seeds: dict[str, dict[str, float]] = {}
        self._key_holders: dict[str, set[str]] = {}

    def seed(self, tenant_id: str, limits: Mapping[str, float]) -> None:
        """First limits for one tenant, used only if it has none stored yet."""
        self._seeds[tenant_id] = clean_limits(limits)

    def settings(self, tenant_id: str) -> ApproverSettings:
        """What is in force now. Raises when it can't be read; callers must then refuse."""
        stored = self._store().approvers(tenant_id)
        limits = self._seeds.get(tenant_id, self._default_seed)
        if stored is None and limits:
            first = ApproverSettings(1, limits)
            if self._store().publish_approvers(tenant_id, first, by="configuration"):
                self._evidence.append(tenant_id, "limits_seeded", "-", {"version": 1, "limits": dict(limits)})
            stored = self._store().approvers(tenant_id)  # another server may have been first
        return stored or ApproverSettings()

    # ---- who could confirm something ------------------------------------------------
    def know(self, tenant_id: str, who: str) -> None:
        """This person can review for as long as this server runs (they hold a key)."""
        self._key_holders.setdefault(tenant_id, set()).add(person(who))

    def signed_in(self, tenant_id: str, who: str) -> None:
        """This person can review, and is known on every server for a while (single sign-on has no list to ask)."""
        self._store().saw_reviewer(tenant_id, person(who))

    def reviewers(self, tenant_id: str) -> set[str]:
        recent = self._store().reviewers_since(tenant_id, datetime.now(UTC) - SEEN_FOR)
        return self._key_holders.get(tenant_id, set()) | recent

    # ---- changes ---------------------------------------------------------------------
    def proposals(self, tenant_id: str) -> list[ApproverProposal]:
        """Newest first."""
        return [ApproverProposal(**d) for d in self._store().approver_proposals(tenant_id)]

    def propose_limit(self, tenant_id: str, who: str, limit: float | None, *, proposer: str,
                      note: str) -> ApproverProposal:
        who = person(who)
        if not who or not proposer or not note.strip():
            raise ApproverError("name the person and say why this change is needed")
        if limit is not None:
            limit = clean_limits({who: limit})[who]
        previous = self.settings(tenant_id).limits.get(who)
        if limit == previous:
            raise ApproverError("that is already their limit")
        p = ApproverProposal(f"al_{secrets.token_hex(6)}", who, limit, previous, proposer, note.strip(),
                             datetime.now(UTC).isoformat())
        self._store().save_approver_proposal(tenant_id, asdict(p))
        self._evidence.append(tenant_id, "limit_proposed", "-", {
            "person": who, "from": previous, "to": limit, "proposer": proposer, "note": p.note, "proposal_id": p.id})
        return p

    def propose_break_glass(self, tenant_id: str, who: str, *, proposer: str, note: str) -> ApproverProposal:
        """Name the tenant's one break-glass approver. An empty name turns it off."""
        who = person(who)
        if not proposer or not note.strip():
            raise ApproverError("say why this change is needed")
        previous = self.settings(tenant_id).break_glass
        if (who or None) == previous:
            raise ApproverError("that is already the case")
        p = ApproverProposal(f"bg_{secrets.token_hex(6)}", who, None, None, proposer, note.strip(),
                             datetime.now(UTC).isoformat(), kind="break_glass", previous_person=previous)
        self._store().save_approver_proposal(tenant_id, asdict(p))
        self._evidence.append(tenant_id, "break_glass_proposed", "-", {
            "from": previous, "to": who or None, "proposer": proposer, "note": p.note, "proposal_id": p.id})
        return p

    def propose_trust_caller_facts(self, tenant_id: str, enabled: bool, *, proposer: str,
                                   note: str) -> ApproverProposal:
        """Whether money actions may be decided on facts nobody verified, for tenants without a facts provider."""
        return self._propose_switch(tenant_id, "trust_caller_facts", enabled, proposer=proposer, note=note)

    def propose_assistant_money(self, tenant_id: str, enabled: bool, *, proposer: str, note: str) -> ApproverProposal:
        """Whether the chat assistant may ask for actions that move money. It never changes how they are decided."""
        return self._propose_switch(tenant_id, "assistant_money", enabled, proposer=proposer, note=note)

    def _propose_switch(self, tenant_id: str, name: str, enabled: bool, *, proposer: str,
                        note: str) -> ApproverProposal:
        if not proposer or not note.strip():
            raise ApproverError("say why this change is needed")
        if getattr(self.settings(tenant_id), name) == enabled:
            raise ApproverError("that is already the case")
        p = ApproverProposal(f"{SWITCHES[name]}_{secrets.token_hex(6)}", "", None, None, proposer, note.strip(),
                             datetime.now(UTC).isoformat(), kind=name, enabled=enabled)
        self._store().save_approver_proposal(tenant_id, asdict(p))
        self._evidence.append(tenant_id, f"{name}_proposed", "-", {
            "from": not enabled, "to": enabled, "proposer": proposer, "note": p.note, "proposal_id": p.id})
        return p

    def _open(self, tenant_id: str, proposal_id: str) -> ApproverProposal:
        p = next((p for p in self.proposals(tenant_id) if p.id == proposal_id), None)
        if p is None:
            raise ApproverError("no such proposal")
        if p.status != "open":
            raise ApproverError(f"proposal is already {p.status}")
        return p

    def publish(self, tenant_id: str, proposal_id: str, *, approver: str, reason: str) -> ApproverSettings:
        p = self._open(tenant_id, proposal_id)
        glass = p.kind == "break_glass"
        switch = p.kind in SWITCHES
        change = ({"from": p.previous_person, "to": p.person or None} if glass
                  else {"from": not p.enabled, "to": p.enabled} if switch
                  else {"person": p.person, "from": p.previous, "to": p.limit})
        said = {**change, "proposer": p.proposer, "approver": approver, "reason": reason.strip(), "proposal_id": p.id}

        def refuse(why: str) -> ApproverError:
            self._evidence.append(tenant_id, f"{p.kind}_refused", "-", {**said, "why": why})
            return ApproverError(why)

        if not approver or not reason.strip():
            raise ApproverError("publishing needs a named person and a reason")
        if person(approver) == person(p.proposer):
            raise refuse("you proposed this change, so someone else has to publish it")
        if p.raises and person(approver) == p.person:
            raise refuse("this names you, so someone else has to publish it" if glass
                         else "this raises your own limit, so someone else has to publish it")
        now = self.settings(tenant_id)
        if ((now.break_glass != p.previous_person) if glass else (getattr(now, p.kind) == p.enabled) if switch
                else (now.limits.get(p.person) != p.previous)):
            raise ApproverError("this changed since it was proposed; propose it again")
        if glass:
            new = replace(now, version=now.version + 1, break_glass=p.person or None)
        elif switch:
            on = p.enabled is True
            new = replace(now, version=now.version + 1, **{p.kind: on})  # type: ignore[arg-type]
        else:
            limits = {w: c for w, c in now.limits.items() if w != p.person}
            if p.limit is not None:
                limits[p.person] = p.limit
            new = replace(now, version=now.version + 1, limits=limits)
        done = replace(p, status="published", decided_by=approver, decided_reason=reason.strip())
        if not self._store().publish_approvers(tenant_id, new, by=approver, proposal=asdict(done)):
            raise ApproverError("someone else changed these settings just now; reload and try again")
        self._evidence.append(tenant_id, f"{p.kind}_published", "-", {**said, "version": new.version})
        return new

    def withdraw(self, tenant_id: str, proposal_id: str, *, by: str, reason: str) -> None:
        p = self._open(tenant_id, proposal_id)
        if not by or not reason.strip():
            raise ApproverError("withdrawing needs a named person and a reason")
        done = replace(p, status="withdrawn", decided_by=by, decided_reason=reason.strip())
        if not self._store().close_approver_proposal(tenant_id, asdict(done)):
            raise ApproverError("proposal is no longer open")
        self._evidence.append(tenant_id, f"{p.kind}_withdrawn", "-", {"proposal_id": p.id, "by": by,
                                                                    "reason": reason.strip()})

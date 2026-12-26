"""Closing "it did not happen" alone: one named person, only when nobody else could confirm it, always flagged."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from test_reconcile import ask, close, kinds, unclear

from verita_gateway import (
    ApprovalRefused,
    ApproverError,
    Gateway,
    GatewayError,
    InMemoryEvidenceStore,
    ProviderCheck,
    RequestState,
    approvers,
)

LIMITS = {"junior": 50}  # the request is for 100, so closing it takes two people


def appoint(g: Gateway, who: str = "maya") -> None:
    p = g.approvers.propose_break_glass("t1", who, proposer="ravi", note="only one senior reviewer")
    g.approvers.publish("t1", p.id, approver="neha", reason="agreed")


def team(*people: str, answer: ProviderCheck | Exception | None = None, appointed: str | None = "maya",
         **kw: Any) -> tuple[Gateway, InMemoryEvidenceStore, str]:
    g, ev, rid, _ = unclear(answer, limits=LIMITS, **kw)
    for p in people:
        g.approvers.know("t1", p)
    if appointed:
        appoint(g, appointed)
    return g, ev, rid


def test_the_only_covering_reviewer_closes_it_alone_and_it_is_flagged() -> None:
    g, ev, rid = team("Maya", "junior")
    assert close(g, rid, False, break_glass=True) is RequestState.FAILED
    assert kinds(ev)[-2:] == ["break_glass_used", "reconciled"]
    assert ev.payloads("t1")[ev.records("t1")[-1].seq]["break_glass"] is True
    [use] = g.break_glass_uses("t1")
    assert (use["request_id"], use["reviewer"], use["amount"]) == (rid, "maya", 100)
    assert g.break_glass_uses("t2") == []
    assert not ask(g).repeat


def test_it_is_off_by_default_and_never_happens_by_accident() -> None:
    g, ev, rid = team("maya", "junior", appointed=None)
    with pytest.raises(ApprovalRefused, match="aren't this company's"):
        close(g, rid, False, break_glass=True)
    assert kinds(ev)[-1] == "reconcile_refused"
    appoint(g)
    assert close(g, rid, False) is RequestState.NEEDS_RECONCILIATION  # not asked for: the normal first opinion
    assert "break_glass_used" not in kinds(ev)
    assert close(g, rid, False, break_glass=True) is RequestState.FAILED  # she may still use it afterwards


@pytest.mark.parametrize(("people", "reviewer", "why"), [
    (("maya", "junior", "neha"), "maya", "neha can confirm"),
    (("maya", "zoe"), "zoe", "aren't this company's"),
    ((), "maya", "list of reviewers isn't known"),
    (("neha",), "maya", "list of reviewers isn't known")])
def test_when_it_is_refused(people: tuple[str, ...], reviewer: str, why: str) -> None:
    g, _, rid = team(*people)
    with pytest.raises(ApprovalRefused, match=why):
        close(g, rid, False, reviewer=reviewer, break_glass=True)
    assert g.get("t1", rid).state is RequestState.NEEDS_RECONCILIATION and g.break_glass_uses("t1") == []


def test_the_other_rules_still_apply() -> None:
    g, _, rid = team("ravi", "maya", requested_by="ravi")
    assert g.break_glass_problem("t1", rid, "maya") is None  # the requester couldn't confirm it anyway
    g, _, rid = team("maya", requested_by="maya")
    with pytest.raises(GatewayError, match="you made this request"):
        close(g, rid, False, break_glass=True)
    g, _, rid = team("maya", answer=ProviderCheck(found=True, reference="rf_9"))
    with pytest.raises(GatewayError, match="did happen"):
        close(g, rid, False, break_glass=True)
    with pytest.raises(GatewayError, match="only for recording"):
        close(g, rid, True, reference="rf_9", break_glass=True)
    g, _, rid = team("junior", appointed="junior")
    with pytest.raises(ApprovalRefused, match="Above your approval limit"):
        close(g, rid, False, reviewer="junior", break_glass=True)


def test_after_someone_elses_opinion_it_is_an_ordinary_second_one() -> None:
    g, ev, rid = team("maya")
    close(g, rid, False, reviewer="neha")
    assert close(g, rid, False, break_glass=True) is RequestState.FAILED
    assert "break_glass_used" not in kinds(ev)
    assert ev.payloads("t1")[ev.records("t1")[-1].seq]["first_reviewer"] == "neha"


def test_a_silent_provider_is_noted() -> None:
    g, _, rid = team("maya", answer=TimeoutError())
    close(g, rid, False, break_glass=True)
    assert g.break_glass_uses("t1")[0]["provider_answered"] is False


def test_a_recent_sign_in_counts_as_a_reviewer(monkeypatch: pytest.MonkeyPatch) -> None:
    g, _, rid = team("maya")
    g.approvers.signed_in("t1", "Neha")
    assert "neha can confirm" in (g.break_glass_problem("t1", rid, "maya") or "")
    monkeypatch.setattr(approvers, "SEEN_FOR", timedelta(seconds=-1))
    assert g.break_glass_problem("t1", rid, "maya") is None


def test_naming_someone_takes_two_people_and_never_the_person_named() -> None:
    g, ev, _ = team(appointed=None)
    book = g.approvers
    p = book.propose_break_glass("t1", "maya", proposer="ravi", note="x")
    for who, why in (("Maya", "names you"), ("ravi", "you proposed")):
        with pytest.raises(ApproverError, match=why):
            book.publish("t1", p.id, approver=who, reason="ok")
    assert kinds(ev)[-3:] == ["break_glass_proposed", "break_glass_refused", "break_glass_refused"]
    assert book.publish("t1", p.id, approver="neha", reason="ok").limits == LIMITS  # limits are kept
    limit = book.propose_limit("t1", "junior", 60, proposer="ravi", note="x")
    assert book.publish("t1", limit.id, approver="neha", reason="ok").break_glass == "maya"
    off = book.propose_break_glass("t1", "", proposer="ravi", note="hired a second one")
    assert book.publish("t1", off.id, approver="maya", reason="ok").break_glass is None  # giving it up is fine
    with pytest.raises(ApproverError, match="already the case"):
        book.propose_break_glass("t1", " ", proposer="ravi", note="x")

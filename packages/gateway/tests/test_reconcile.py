"""Closing an unknown outcome: a person records it, the provider can contradict them, two people when it matters."""

from __future__ import annotations

import copy
import time
from datetime import timedelta
from typing import Any

import pytest
from gw_helpers import GOOD, FakeConnector, make_gateway

from verita_gateway import (
    ApprovalRefused,
    DecisionOutcome,
    DecisionRequest,
    ExecutionResult,
    Gateway,
    GatewayError,
    InMemoryEvidenceStore,
    InvalidTransition,
    ProviderCheck,
    RequestState,
    Sweeper,
    verify_chain,
)


class Lost(FakeConnector):
    """The answer never arrives. `answer` is what the provider says when asked later."""

    def __init__(self, answer: ProviderCheck | Exception | None = None) -> None:
        super().__init__(raise_exc=True)
        self.answer = answer

    def check(self, action: str, args: dict[str, Any], idempotency_key: str) -> ProviderCheck | None:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def ask(g: Gateway, **kw: Any) -> DecisionOutcome:
    return g.decide(DecisionRequest(tenant_id="t1", action="refund_payment", context=copy.deepcopy(GOOD),
                                    args={"payment_id": "pay_1", "amount": 100}, **kw))


def unclear(answer: ProviderCheck | Exception | None = None, limits: dict[str, float] | None = None,
            **kw: Any) -> tuple[Gateway, InMemoryEvidenceStore, str, Lost]:
    conn = Lost(answer)
    g, ev, _ = make_gateway(connector=conn, limits=limits)
    out = ask(g, **kw)
    rid = out.decision.request_id
    g.execute("t1", rid, token=out.token or "", idempotency_key="k")
    assert g.get("t1", rid).state is RequestState.NEEDS_RECONCILIATION
    return g, ev, rid, conn


def close(g: Gateway, rid: str, happened: bool, reviewer: str = "maya", **kw: Any) -> RequestState:
    return g.reconcile("t1", rid, happened=happened, reviewer=reviewer, reason="checked", **kw).state


def kinds(ev: InMemoryEvidenceStore) -> list[str]:
    return [r.kind for r in ev.records("t1")]


def test_it_happened_records_the_reference_and_replaces_the_unknown_result() -> None:
    g, ev, rid, conn = unclear()
    assert close(g, rid, True, reference="rf_9") is RequestState.EXECUTED
    retry = g.execute("t1", rid, token="lost", idempotency_key="k")
    assert retry.ok and retry.reference == "rf_9" and len(conn.calls) == 1
    last = ev.payloads("t1")[ev.records("t1")[-1].seq]
    assert kinds(ev)[-1] == "reconciled" and last["reviewer"] == "maya" and last["reason"] == "checked"
    assert verify_chain(ev.records("t1")).ok


def test_it_did_not_happen_frees_the_target_and_the_old_key_never_runs_again() -> None:
    g, _, rid, conn = unclear()
    assert ask(g).repeat
    assert close(g, rid, False) is RequestState.FAILED
    retry = g.execute("t1", rid, token="lost", idempotency_key="k")
    assert not retry.ok and not retry.outcome_unknown and len(conn.calls) == 1
    assert not ask(g).repeat


def test_what_closing_needs() -> None:
    g, ev, rid, _ = unclear(requested_by="ravi")
    with pytest.raises(GatewayError, match="someone else has to close"):
        close(g, rid, False, reviewer="ravi")
    assert kinds(ev)[-1] == "reconcile_refused"
    with pytest.raises(GatewayError, match="reason"):
        g.reconcile("t1", rid, happened=False, reviewer="maya", reason=" ")
    with pytest.raises(GatewayError, match="reference"):
        close(g, rid, True, reference=" ")
    assert g.get("t1", rid).state is RequestState.NEEDS_RECONCILIATION
    close(g, rid, False)
    with pytest.raises(InvalidTransition):
        close(g, rid, True, reference="rf_9")


@pytest.mark.parametrize(("answer", "happened", "reference", "why"), [
    (ProviderCheck(found=True, reference="rf_9"), False, None, "did happen"),
    (ProviderCheck(found=False), True, "rf_9", "no record"),
    (ProviderCheck(found=True, reference="rf_9"), True, "rf_8", "different reference")])
def test_the_provider_overrules_the_reviewer(answer: ProviderCheck, happened: bool, reference: str | None,
                                             why: str) -> None:
    g, ev, rid, _ = unclear(answer)
    with pytest.raises(GatewayError, match=why):
        close(g, rid, happened, reference=reference)
    assert g.get("t1", rid).state is RequestState.NEEDS_RECONCILIATION
    assert kinds(ev)[-2:] == ["provider_checked", "reconcile_refused"]


def test_above_the_limit_two_different_people_say_it_did_not_happen() -> None:
    g, ev, rid, _ = unclear(limits={"junior": 50}, requested_by="ravi")
    with pytest.raises(ApprovalRefused, match="Above your approval limit of 50"):
        close(g, rid, False, reviewer="Junior")
    assert kinds(ev)[-1] == "reconcile_refused"
    assert close(g, rid, False) is RequestState.NEEDS_RECONCILIATION
    assert kinds(ev)[-1] == "reconcile_proposed" and ask(g).repeat
    with pytest.raises(GatewayError, match="second person"):
        close(g, rid, False)
    with pytest.raises(GatewayError, match="someone else"):
        close(g, rid, False, reviewer="ravi")
    assert close(g, rid, False, reviewer="neha") is RequestState.FAILED
    assert ev.payloads("t1")[ev.records("t1")[-1].seq]["first_reviewer"] == "maya"


@pytest.mark.parametrize("answer", [ProviderCheck(found=None, detail="http 503"), TimeoutError()])
def test_a_provider_that_cannot_answer_means_two_people(answer: ProviderCheck | Exception) -> None:
    g, _, rid, _ = unclear(answer)
    assert close(g, rid, False) is RequestState.NEEDS_RECONCILIATION
    assert close(g, rid, False, reviewer="neha") is RequestState.FAILED


# ---- sweeper -------------------------------------------------------------------------------
class Dies(FakeConnector):
    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        raise AssertionError("the sweeper must not call a connector")


def abandoned() -> tuple[Gateway, str]:
    g, _, _ = make_gateway(connector=Dies())
    rid = ask(g).decision.request_id
    g._store.transition("t1", rid, {RequestState.AUTHORIZED}, RequestState.EXECUTING, idempotency_key="k",
                        connector_called_at=g.get("t1", rid).updated_at)
    return g, rid


def test_the_sweeper_settles_requests_without_anyone_looking() -> None:
    g, rid = abandoned()
    assert Sweeper(g).run_once() == 0  # it may still be running
    g._stall_after = timedelta(0)
    sweeper = Sweeper(g, interval=0.01).start()
    try:
        deadline = time.monotonic() + 5
        while g.get("t1", rid).state is RequestState.EXECUTING and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        sweeper.stop()
    assert g.get("t1", rid).state is RequestState.NEEDS_RECONCILIATION and sweeper._thread is None


def test_one_tenants_trouble_does_not_stop_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    g, _ = abandoned()
    seen, real = [], g.recover_stalled

    def flaky(tenant: str) -> Any:
        seen.append(tenant)
        if tenant == "t1":
            raise ConnectionError
        return real(tenant)

    monkeypatch.setattr(g, "recover_stalled", flaky)
    assert Sweeper(g).run_once() == 0 and seen == ["t1", "t2"]


# ---- suggestions once the provider's window has passed ------------------------------------------
NOTHING = ProviderCheck(found=False, detail="no such refund")


def aged(answer: ProviderCheck | Exception | None, hours: float,
         **kw: Any) -> tuple[Gateway, InMemoryEvidenceStore, str, Lost]:
    g, ev, rid, conn = unclear(answer, **kw)
    called = g.get("t1", rid).connector_called_at
    assert called is not None
    held = {RequestState.NEEDS_RECONCILIATION}
    g._store.transition("t1", rid, held, RequestState.NEEDS_RECONCILIATION,
                        connector_called_at=called - timedelta(hours=hours))
    return g, ev, rid, conn


def test_a_stale_unknown_gets_one_suggestion_and_stays_open() -> None:
    g, ev, rid, conn = aged(NOTHING, 48.1)
    for _ in range(3):
        assert Sweeper(g).run_once() == 0
    rec = g.get("t1", rid)
    assert rec.suggested_at and rec.state is RequestState.NEEDS_RECONCILIATION and rec.result.outcome_unknown  # type: ignore[union-attr]
    assert kinds(ev).count("reconcile_suggested") == 1 and len(conn.calls) == 1
    assert ask(g).repeat  # the target is still held
    [said] = [ev.payloads("t1")[r.seq] for r in ev.records("t1") if r.kind == "reconcile_suggested"]
    assert said["window_hours"] == 48 and said["happened"] is False


def test_no_suggestion_before_the_window_or_without_a_clear_no() -> None:
    for answer, hours in ((NOTHING, 47.9), (ProviderCheck(found=True, reference="rf_9"), 99), (None, 99),
                          (ProviderCheck(found=None), 99), (TimeoutError(), 99)):
        g, ev, rid, _ = aged(answer, hours)
        assert g.suggest_outcomes("t1") == [] and g.get("t1", rid).suggested_at is None
        assert "reconcile_suggested" not in kinds(ev)


def test_each_connector_has_its_own_window() -> None:
    g, _, _, conn = aged(NOTHING, 5)
    conn.settlement_window = timedelta(hours=6)  # type: ignore[attr-defined]
    assert g.suggest_outcomes("t1") == []
    conn.settlement_window = timedelta(hours=4)  # type: ignore[attr-defined]
    assert len(g.suggest_outcomes("t1")) == 1


def test_a_provider_without_an_answer_is_asked_again_only_after_a_while() -> None:
    g, _, rid, conn = aged(ProviderCheck(found=None), 99)
    asked: list[str] = []
    real = conn.check
    conn.check = lambda *a: asked.append("x") or real(*a)  # type: ignore[method-assign,func-returns-value]
    for _ in range(3):
        g.suggest_outcomes("t1")
    assert len(asked) == 1
    conn.answer = NOTHING
    g._store.transition("t1", rid, {RequestState.NEEDS_RECONCILIATION}, RequestState.NEEDS_RECONCILIATION,
                        provider_asked_at=g.get("t1", rid).provider_asked_at - timedelta(hours=1))  # type: ignore[operator]
    assert len(g.suggest_outcomes("t1")) == 1 and len(asked) == 2


def test_a_suggestion_is_not_an_opinion_and_every_rule_still_applies() -> None:
    g, _, rid, conn = aged(NOTHING, 49, limits={"junior": 50})
    g.suggest_outcomes("t1")
    with pytest.raises(ApprovalRefused):
        close(g, rid, False, reviewer="junior")
    assert close(g, rid, False) is RequestState.NEEDS_RECONCILIATION  # still the first of two people
    conn.answer = ProviderCheck(found=True, reference="rf_9")  # it turned up after all
    with pytest.raises(GatewayError, match="did happen"):
        close(g, rid, False, reviewer="neha")
    conn.answer = NOTHING
    assert close(g, rid, False, reviewer="neha") is RequestState.FAILED


def test_trouble_with_one_provider_does_not_stop_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    g, _, _, _ = aged(NOTHING, 99)
    seen: list[str] = []

    def flaky(tenant: str) -> Any:
        seen.append(tenant)
        raise ConnectionError

    monkeypatch.setattr(g, "suggest_outcomes", flaky)
    assert Sweeper(g).run_once() == 0 and seen == ["t1", "t2"]

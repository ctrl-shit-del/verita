"""A request never stays in EXECUTING, and an unclear outcome is never executed again."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
from typing import Any

import pytest
from gw_helpers import GOOD, FakeConnector, make_gateway

from verita_gateway import DecisionRequest, ExecutionResult, Gateway, InvalidTransition, RequestState, TokenError
from verita_gateway.mcp_proxy import GovernedToolProxy


class FailsAfterDeciding:
    """Facts can be read while deciding, then the source goes away."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any]:
        self.calls += 1
        if self.calls > 1:
            raise self.exc
        return copy.deepcopy(GOOD)


class Raises(FakeConnector):
    """The far side acts, then the caller never hears back."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        self.calls.append((action, args, idempotency_key))
        raise self.exc


def start(g: Gateway) -> tuple[str, str]:
    out = g.decide(DecisionRequest(tenant_id="t1", action="reverse_fee", args={"amount": 29, "fee_type": "late", "fee_id": "fee_1"},
                                   context=copy.deepcopy(GOOD)))
    assert out.token
    return out.decision.request_id, out.token


def state(g: Gateway, rid: str) -> RequestState:
    return g.get("t1", rid).state


def last(ev: Any) -> tuple[str, dict[str, Any]]:
    rec = ev.records("t1")[-1]
    return rec.kind, ev.payloads("t1")[rec.seq]


# ---- before the connector ------------------------------------------------------------------
def test_unreadable_facts_block_and_a_retry_gets_the_same_answer() -> None:
    g, ev, conn = make_gateway(context=FailsAfterDeciding(ConnectionError("password=hunter2")))  # type: ignore[arg-type]
    rid, token = start(g)
    first = g.execute("t1", rid, token=token, idempotency_key="k")
    assert not first.ok and first.error == "fresh check unavailable" and not first.outcome_unknown
    assert state(g, rid) is RequestState.BLOCKED and conn.calls == []
    kind, body = last(ev)
    assert kind == "blocked" and body["state"] == "blocked" and body["result"]["detail"] == {"cause": "ConnectionError"}
    assert "hunter2" not in str(body)
    records = len(ev.records("t1"))
    assert g.execute("t1", rid, token=token, idempotency_key="k") == first
    assert len(ev.records("t1")) == records and conn.calls == []


def test_an_interrupt_while_reading_facts_blocks_and_still_propagates() -> None:
    g, _, conn = make_gateway(context=FailsAfterDeciding(KeyboardInterrupt()))  # type: ignore[arg-type]
    rid, token = start(g)
    with pytest.raises(KeyboardInterrupt):
        g.execute("t1", rid, token=token, idempotency_key="k")
    assert state(g, rid) is RequestState.BLOCKED and conn.calls == []


def test_the_call_is_not_made_unless_it_could_be_marked_first(monkeypatch: pytest.MonkeyPatch) -> None:
    g, _, conn = make_gateway()
    rid, token = start(g)
    real = g._store.transition

    def transition(*a: Any, **kw: Any) -> Any:
        if "connector_called_at" in kw:
            raise ConnectionError
        return real(*a, **kw)

    monkeypatch.setattr(g._store, "transition", transition)
    assert g.execute("t1", rid, token=token, idempotency_key="k").error == "fresh check unavailable"
    assert state(g, rid) is RequestState.BLOCKED and conn.calls == []


# ---- after the connector -------------------------------------------------------------------
def test_a_crash_after_the_call_needs_reconciliation_and_is_never_repeated() -> None:
    conn = Raises(TimeoutError("read timed out"))
    g, ev, _ = make_gateway(connector=conn)
    rid, token = start(g)
    first = g.execute("t1", rid, token=token, idempotency_key="k")
    assert first.outcome_unknown and first.error == "connector_error: TimeoutError"
    assert state(g, rid) is RequestState.NEEDS_RECONCILIATION
    kind, body = last(ev)
    assert kind == "execution" and body["state"] == "needs_reconciliation"
    assert g.execute("t1", rid, token=token, idempotency_key="k") == first
    with pytest.raises(TokenError):
        g.execute("t1", rid, token=token, idempotency_key="another")
    assert len(conn.calls) == 1


def test_a_connector_can_report_that_it_does_not_know() -> None:
    class Unsure(FakeConnector):
        def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
            return ExecutionResult(ok=False, error="gave up after 3 attempts", outcome_unknown=True)

    g, _, _ = make_gateway(connector=Unsure())
    rid, token = start(g)
    g.execute("t1", rid, token=token, idempotency_key="k")
    assert state(g, rid) is RequestState.NEEDS_RECONCILIATION


def test_a_clear_refusal_is_still_a_failure() -> None:
    g, _, _ = make_gateway(connector=FakeConnector(fail=True))
    rid, token = start(g)
    assert not g.execute("t1", rid, token=token, idempotency_key="k").outcome_unknown
    assert state(g, rid) is RequestState.FAILED


def test_a_cancelled_async_call_needs_reconciliation() -> None:
    g, _, _ = make_gateway()
    rid, token = start(g)

    class Slow:
        async def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
            await asyncio.sleep(60)
            raise AssertionError

    async def main() -> None:
        task = asyncio.create_task(g.execute_async("t1", rid, token=token, idempotency_key="k", connector=Slow()))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert state(g, rid) is RequestState.NEEDS_RECONCILIATION


def test_the_mcp_proxy_does_not_call_an_unknown_outcome_failed() -> None:
    class Downstream:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            raise TimeoutError

    g, _, _ = make_gateway()
    call = GovernedToolProxy(g, "t1", Downstream()).call("reverse_fee", {"amount": 29, "fee_type": "late", "fee_id": "fee_1"},
                                                         context=copy.deepcopy(GOOD))
    assert asyncio.run(call).status == "needs_reconciliation"


# ---- the process dies ----------------------------------------------------------------------
@pytest.mark.parametrize(("called", "expected"), [
    (False, RequestState.BLOCKED), (True, RequestState.NEEDS_RECONCILIATION)])
@pytest.mark.parametrize("via", ["sweep", "retry"])
def test_a_dead_process_is_settled_later(monkeypatch: pytest.MonkeyPatch, called: bool, expected: RequestState,
                                         via: str) -> None:
    conn = Raises(TimeoutError())
    g, ev, _ = make_gateway(connector=conn if called else None,
                            context=None if called else FailsAfterDeciding(OSError()))  # type: ignore[arg-type]
    rid, token = start(g)
    with monkeypatch.context() as m:  # killed: nothing after this point gets to run
        m.setattr(g, "_finish", lambda *a: (_ for _ in ()).throw(SystemExit))
        with pytest.raises(SystemExit):
            g.execute("t1", rid, token=token, idempotency_key="k")
    assert state(g, rid) is RequestState.EXECUTING
    assert g.recover_stalled("t1") == []  # too early: it could still be running
    with pytest.raises(InvalidTransition, match="still executing"):
        g.execute("t1", rid, token=token, idempotency_key="k")

    g._stall_after = timedelta(0)
    if via == "sweep":
        assert [r.request.request_id for r in g.recover_stalled("t1")] == [rid]
    result = g.execute("t1", rid, token=token, idempotency_key="k")
    assert state(g, rid) is expected and result.outcome_unknown is called
    assert last(ev)[1]["state"] == expected.value
    assert g.execute("t1", rid, token=token, idempotency_key="k") == result and g.recover_stalled("t1") == []
    assert len(conn.calls) == int(called)


def test_a_slow_attempt_given_up_on_before_its_call_never_makes_it() -> None:
    g, _, conn = make_gateway()

    class Slow:
        def fresh_context(self, request: DecisionRequest) -> dict[str, Any]:
            if g._store.list("t1", {RequestState.EXECUTING}):
                g._stall_after = timedelta(0)
                assert len(g.recover_stalled("t1")) == 1  # another server decides this one is dead
            return copy.deepcopy(GOOD)

    g._context = Slow()
    rid, token = start(g)
    result = g.execute("t1", rid, token=token, idempotency_key="k")
    assert result.detail == {"cause": "interrupted"} and state(g, rid) is RequestState.BLOCKED and conn.calls == []


def test_a_late_answer_is_kept_in_evidence_but_does_not_change_the_outcome() -> None:
    class Late(FakeConnector):
        def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
            g._stall_after = timedelta(0)
            g.recover_stalled("t1")
            return super().execute(action, args, idempotency_key)

    g, ev, _ = make_gateway(connector=Late())
    rid, token = start(g)
    result = g.execute("t1", rid, token=token, idempotency_key="k")
    assert result.outcome_unknown and state(g, rid) is RequestState.NEEDS_RECONCILIATION
    assert last(ev)[1]["result"]["reference"] == "ref_1"  # what the person reconciling needs
    assert g.execute("t1", rid, token=token, idempotency_key="k") == result


# ---- bookkeeping fails ---------------------------------------------------------------------
def test_an_execution_that_cannot_be_proven_goes_to_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    g, ev, conn = make_gateway()
    rid, token = start(g)

    def down(*a: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(ev, "append", down)
    result = g.execute("t1", rid, token=token, idempotency_key="k")
    assert state(g, rid) is RequestState.NEEDS_RECONCILIATION
    assert result.reference == "ref_1" and result.detail["evidence_error"] == "ConnectionError"
    assert g.execute("t1", rid, token=token, idempotency_key="k") == result and len(conn.calls) == 1


def test_a_lost_idempotency_record_does_not_run_the_action_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    g, _, conn = make_gateway()
    rid, token = start(g)

    def down(*a: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(g._store, "put_idempotent", down)
    first = g.execute("t1", rid, token=token, idempotency_key="k")
    assert first.ok and g.execute("t1", rid, token=token, idempotency_key="k") == first and len(conn.calls) == 1

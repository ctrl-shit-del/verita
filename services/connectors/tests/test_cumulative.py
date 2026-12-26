"""Refunds on one payment are added up: a second one needs a person, and the total never passes what was captured."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient

from verita_connectors.payments import (
    RazorpayError,
    RazorpayRefundConnector,
)
from verita_connectors.payments.razorpay_mock import MockRazorpay, build_app
from verita_gateway import (
    DecisionOutcome,
    DecisionRequest,
    ExecutionResult,
    Gateway,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    PaidBack,
    PolicyRegistry,
    RequestState,
    Tier,
    TokenSigner,
    TokenVerifier,
)

POLICIES = Path(__file__).resolve().parents[3] / "policies"
ORIGINAL = 400


class Customer:
    """The tenant's own records. Knows what was captured, not what was refunded."""

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any]:
        return {"profile": {"standing": "good"},
                "history": {"refunds_30d": 0, "payment_amount": ORIGINAL, "refunded_so_far": 0,
                            "fee_reversals_90d": 0, "fee_amount": 34}}


class Provider:
    def __init__(self) -> None:
        self.record: list[PaidBack] = []
        self.calls = 0
        self.lose_answer = self.down = False

    def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        self.calls += 1
        if self.lose_answer:
            raise TimeoutError
        return ExecutionResult(ok=True, reference=f"rf_{self.calls}")

    def paid_back(self, action: str, target: str) -> list[PaidBack]:
        if self.down:
            raise ConnectionError
        return list(self.record)


class World:
    action, target, pack = "refund_payment", "payment_id", "fintech"
    extra: ClassVar[dict[str, Any]] = {}

    def __init__(self, facts: Any = None) -> None:
        self.provider, self.store, signer = Provider(), InMemoryRequestStore(), TokenSigner()
        self.evidence = InMemoryEvidenceStore()
        self.gw = Gateway(registries={"t": PolicyRegistry.from_directory(POLICIES / self.pack)}, store=self.store,
                          evidence=self.evidence, signer=signer, connectors={self.action: self.provider},
                          verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()), context_provider=facts or Customer())

    def ask(self, amount: float, target: str = "pay_1") -> DecisionOutcome:
        return self.gw.decide(DecisionRequest(tenant_id="t", action=self.action,
                                              args={self.target: target, "amount": amount, **self.extra}))

    def run(self, out: DecisionOutcome) -> ExecutionResult:
        rid = out.decision.request_id
        token = out.token or self.gw.approve("t", rid, approver="maya", reason="ok")
        return self.gw.execute("t", rid, token=token, idempotency_key=rid)

    def so_far(self, target: str = "pay_1") -> tuple[float, float]:
        policy = self.gw.policy("t", self.action)
        assert policy is not None and policy.action.cumulative is not None
        history = self.gw._facts(DecisionRequest(tenant_id="t", action=self.action,
                                                 args={self.target: target, "amount": 1}), policy).used["history"]
        return history[policy.action.cumulative.so_far], history[policy.action.cumulative.remaining]


@pytest.fixture
def w() -> World:
    return World()


def test_200_then_200_of_400_needs_approval(w: World) -> None:
    first = w.ask(200)
    assert first.decision.tier is Tier.AUTO and w.run(first).ok
    second = w.ask(200)
    assert second.state is RequestState.AWAITING_APPROVAL and second.decision.matched_clause == "RF-8"
    assert w.run(second).ok and w.so_far() == (400, 0)
    assert w.ask(0.01).decision.tier is Tier.ESCALATE  # nothing is left


def test_200_then_300_of_400_escalates(w: World) -> None:
    w.run(w.ask(200))
    out = w.ask(300)
    assert out.decision.tier is Tier.ESCALATE and out.decision.matched_clause == "RF-7" and out.token is None


def test_a_tiny_second_refund_still_needs_a_person_and_other_payments_do_not(w: World) -> None:
    w.run(w.ask(1))
    assert w.ask(0.5).decision.tier is Tier.APPROVAL
    assert w.ask(1, "pay_2").decision.tier is Tier.AUTO


def test_an_earlier_refund_with_an_unknown_outcome_counts_until_closed(w: World) -> None:
    w.provider.lose_answer = True
    first = w.ask(200)
    w.run(first)
    rid = first.decision.request_id
    assert w.gw.get("t", rid).state is RequestState.NEEDS_RECONCILIATION and w.so_far() == (200, 200)
    # Requests from before exclusive_on hold no target, so only the sum stands in the way.
    w.store.transition("t", rid, {RequestState.NEEDS_RECONCILIATION}, RequestState.NEEDS_RECONCILIATION,
                       exclusive_key=None)
    assert w.ask(300).decision.matched_clause == "RF-7"
    second = w.ask(200)
    assert second.decision.tier is Tier.APPROVAL
    w.gw.reject("t", second.decision.request_id, approver="maya", reason="wait")
    w.gw.reconcile("t", rid, happened=False, reviewer="maya", reason="not in the statement")
    assert w.so_far() == (0, 400) and w.ask(200).decision.tier is Tier.AUTO


def test_an_unknown_refund_is_counted_once_when_the_provider_shows_it(w: World) -> None:
    w.run(w.ask(100))
    w.provider.lose_answer = True
    second = w.ask(100)
    w.run(second)
    assert w.so_far() == (200, 200)  # the provider's record is behind and shows neither
    w.provider.record = [PaidBack(100, second.decision.request_id)]
    assert w.so_far() == (200, 200)  # it shows the unknown one but not yet the first
    w.provider.record.append(PaidBack(100, "first"))
    assert w.so_far() == (200, 200)


def test_the_higher_of_our_record_and_the_providers_wins(w: World) -> None:
    w.provider.record = [PaidBack(150)]  # refunded in the provider's dashboard
    assert w.so_far() == (150, 250) and w.ask(100).decision.tier is Tier.APPROVAL
    w.provider.record = []
    w.gw.reject("t", w.gw.list_requests("t")[0].request.request_id, approver="maya", reason="x")
    w.run(w.ask(200))
    w.provider.record = [PaidBack(150)]
    assert w.so_far() == (200, 200)


def test_what_is_left_is_checked_again_right_before_the_money_moves(w: World) -> None:
    w.run(w.ask(100))
    approved = w.ask(300)
    token = w.gw.approve("t", approved.decision.request_id, approver="maya", reason="ok")
    w.provider.record = [PaidBack(250)]  # someone refunds 150 more in the dashboard after the approval
    rid = approved.decision.request_id
    result = w.gw.execute("t", rid, token=token, idempotency_key=rid)
    assert result.error == "state_changed" and w.provider.calls == 1
    assert w.gw.get("t", rid).state is RequestState.BLOCKED


def test_an_automatic_refund_stops_if_one_appears_in_between(w: World) -> None:
    out = w.ask(100)
    w.provider.record = [PaidBack(1)]
    assert w.run(out).error == "state_changed" and w.provider.calls == 0


def test_an_unreadable_provider_record_fails_closed(w: World) -> None:
    out = w.ask(100)
    w.provider.down = True
    assert not w.run(out).ok and w.provider.calls == 0
    assert w.gw.get("t", out.decision.request_id).state is RequestState.BLOCKED
    assert w.ask(100, "pay_2").decision.tier is Tier.ESCALATE


def test_the_callers_figures_are_never_used(w: World) -> None:
    w.run(w.ask(200))
    out = w.gw.decide(DecisionRequest(
        tenant_id="t", action="refund_payment", args={"payment_id": "pay_1", "amount": 300},
        context={"history": {"refunds_30d": 0, "payment_amount": 9e9, "refunded_so_far": 0,
                             "refundable_remaining": 9e9}}))
    assert out.decision.tier is Tier.ESCALATE


FORGED = {"refunds_30d": 0, "payment_amount": ORIGINAL, "refunded_so_far": 0, "refundable_remaining": ORIGINAL}


class Knows:
    """A tenant's own facts provider that answers with exactly this."""

    def __init__(self, answer: dict[str, Any] | None) -> None:
        self.answer = answer

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        return self.answer


def forge(w: World, **history: Any) -> tuple[DecisionOutcome, dict[str, Any]]:
    """Ask for 200 with invented figures. Returns the outcome and the evidence it left."""
    out = w.gw.decide(DecisionRequest(
        tenant_id="t", action="refund_payment", args={"payment_id": "pay_1", "amount": 200},
        context={"profile": {"standing": "good"}, "history": {**FORGED, **history}}))
    return out, w.evidence.payloads("t")[w.evidence.records("t")[-1].seq]


@pytest.mark.parametrize("known", [
    {"profile": {"standing": "good"}, "history": {"refunds_30d": 0, "payment_amount": ORIGINAL}},
    {"profile": {"standing": "good"}, "history": {}}, {"profile": {"standing": "good"}}, {}])
def test_forged_figures_are_ignored_and_flagged_whatever_the_provider_knows(known: dict[str, Any]) -> None:
    w = World(Knows(known))  # nobody wrapped it: the policy asks for the sum, so the gateway adds it
    w.provider.record = [PaidBack(300)]
    out, said = forge(w)
    assert out.token is None and out.decision.tier is Tier.ESCALATE
    assert said["context"]["history"]["refunded_so_far"] == 300 and said["context_disagrees"] is True
    assert said["context"]["history"].get("refundable_remaining") in (None, 100)
    assert said["context_supplied"]["history"] == FORGED  # what the caller claimed is kept beside it


def test_a_provider_with_nothing_to_say_escalates_and_never_runs() -> None:
    w = World(Knows(None))
    out, said = forge(w)
    assert out.state is RequestState.ESCALATED and out.token is None and w.provider.calls == 0
    assert said["context"] == {} and said["caller_facts_ignored"] == ["history", "profile"]
    assert said["decision"]["evaluation_errors"] == ["context: no verified facts"]


def test_a_provider_that_forgets_the_customer_before_the_money_moves_blocks_it(w: World) -> None:
    out, _ = forge(w)
    assert out.token
    w.gw._context = Knows(None)
    result = w.run(out)
    assert result.error == "fresh check unavailable" and w.provider.calls == 0
    last = w.evidence.records("t")[-1]
    assert last.kind == "blocked" and "no verified facts" in str(w.evidence.payloads("t")[last.seq])


def test_a_providers_own_higher_figure_is_kept() -> None:
    w = World(Knows({"profile": {"standing": "good"}, "history": {  # it knows of refunds made elsewhere
        "refunds_30d": 0, "payment_amount": ORIGINAL, "refunded_so_far": 300, "refundable_remaining": 50}}))
    assert w.so_far() == (300, 50)
    w.provider.record = [PaidBack(380)]
    assert w.so_far() == (380, 20)


def test_forged_figures_on_a_repeat_are_flagged_too(w: World) -> None:
    w.ask(100)
    out, said = forge(w, refundable_remaining=10**6)
    assert out.repeat and said["context_disagrees"] is True


def test_every_earlier_refund_is_counted_however_many(w: World) -> None:
    w.run(w.ask(1))
    done = w.gw.list_requests("t")[0]
    for i in range(300):
        w.store.put(done.model_copy(update={"request": done.request.model_copy(update={"request_id": f"r{i}"})}))
    assert w.so_far() == (301, 99)


def test_small_amounts_add_up_exactly(w: World) -> None:
    w.provider.record = [PaidBack(0.1)] * 3
    assert w.so_far() == (0.3, 399.7)


def razorpay() -> tuple[MockRazorpay, RazorpayRefundConnector]:
    rz = MockRazorpay()
    rz.add_payment("pay_1", ORIGINAL)
    return rz, RazorpayRefundConnector(rz.key_id, rz.key_secret, base_url="http://testserver",
                                       client=TestClient(build_app(rz)), sleep=lambda _s: None)


def test_razorpay_lists_refunds_without_the_failed_ones() -> None:
    rz, conn = razorpay()
    for amount, key in ((100, "req_aaaaaaaaaa"), (50, "req_bbbbbbbbbb")):
        ref = conn.execute("refund_payment", {"payment_id": "pay_1", "amount": amount}, key).reference
    rz.settle(str(ref), "failed")
    assert conn.paid_back("refund_payment", "pay_1") == [PaidBack(100, "req_aaaaaaaaaa")]
    assert conn.paid_back("refund_payment", "not a payment") == []


def test_an_incomplete_razorpay_answer_is_an_error() -> None:
    rz, conn = razorpay()
    for i in range(100):
        conn.execute("refund_payment", {"payment_id": "pay_1", "amount": 1}, f"req_{i:010d}")
    with pytest.raises(RazorpayError, match="too many"):
        conn.paid_back("refund_payment", "pay_1")
    rz.key_secret = "rotated"
    with pytest.raises(RazorpayError, match="401"):
        conn.paid_back("refund_payment", "pay_1")


# ---- fees --------------------------------------------------------------------------------------
class Fees(World):  # a 34 dollar fee; up to 35 is automatic
    action, target, pack = "reverse_fee", "fee_id", "cards"
    extra: ClassVar[dict[str, Any]] = {"fee_type": "late"}


def test_a_fee_reversed_in_parts_needs_a_person_and_stops_at_the_fee() -> None:
    f = Fees()
    first = f.ask(20, "fee_1")
    assert first.decision.tier is Tier.AUTO and f.ask(20, "fee_1").repeat  # one open request per fee
    assert f.run(first).ok and f.so_far("fee_1") == (20, 14)
    assert f.ask(15, "fee_1").decision.matched_clause == "FR-4.5"
    second = f.ask(14, "fee_1")
    assert second.state is RequestState.AWAITING_APPROVAL and second.decision.matched_clause == "FR-4.6"
    assert f.run(second).ok and f.ask(1, "fee_1").decision.tier is Tier.ESCALATE
    assert f.ask(34, "fee_2").decision.tier is Tier.AUTO


def test_a_fee_reversal_with_an_unknown_outcome_counts() -> None:
    f = Fees()
    f.provider.lose_answer = True
    f.run(f.ask(20, "fee_1"))
    assert f.so_far("fee_1") == (20, 14)
    again = f.ask(14, "fee_1")
    assert again.repeat and again.state is RequestState.NEEDS_RECONCILIATION


def test_what_is_left_of_a_fee_is_checked_again_before_it_runs() -> None:
    f = Fees()
    out = f.ask(20, "fee_1")
    f.provider.record = [PaidBack(20)]
    assert f.run(out).error == "state_changed" and f.provider.calls == 0

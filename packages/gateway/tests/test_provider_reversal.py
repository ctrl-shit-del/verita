"""A write that went through and that the provider later says failed (REVERSED_BY_PROVIDER)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from gw_helpers import GOOD, POLICIES, AsAsked

from verita_gateway import (
    DecisionRequest,
    ExecutionResult,
    Gateway,
    GatewayError,
    InMemoryEvidenceStore,
    InMemoryNonceStore,
    InMemoryRequestStore,
    InvalidTransition,
    PolicyRegistry,
    ProviderReversal,
    RequestState,
    Tier,
    TokenSigner,
    TokenVerifier,
    verify_chain,
)
from verita_gateway.execution import StillExecuting

S = RequestState


class Provider:
    def __init__(self) -> None:
        self.n, self.lost, self.inside = 0, False, None
        self.said: ProviderReversal | None = None

    def execute(self, action: str, args: dict[str, Any], key: str) -> ExecutionResult:
        self.n += 1
        if self.inside:
            self.inside(key)
        if self.lost:
            raise TimeoutError
        return ExecutionResult(ok=True, reference=f"ref_{self.n}")

    def reversal(self, action: str, args: dict[str, Any], key: str | None, ref: str | None) -> ProviderReversal | None:
        return self.said


class Setup:
    def __init__(self) -> None:
        self.provider, self.evidence, signer = Provider(), InMemoryEvidenceStore(), TokenSigner()
        self.gw = Gateway(registries={"t": PolicyRegistry.from_directory(POLICIES / "fintech")},
                          store=InMemoryRequestStore(), evidence=self.evidence, signer=signer,
                          verifier=TokenVerifier(signer.public_key, InMemoryNonceStore()),
                          connectors={"refund_payment": self.provider}, context_provider=AsAsked(),
                          stall_after=timedelta(minutes=10))

    def ask(self, amount: float) -> Any:
        return self.gw.decide(DecisionRequest(tenant_id="t", action="refund_payment", context=GOOD,
                                              args={"payment_id": "pay_1", "amount": amount}))

    def paid(self, amount: float = 300) -> str:
        out = self.ask(amount)
        rid = out.decision.request_id
        token = out.token or self.gw.approve("t", rid, approver="maya", reason="ok")
        self.gw.execute("t", rid, token=token, idempotency_key=rid)
        return rid

    def failed(self, ref: str = "ref_1", amount: float | None = 300, **kw: Any) -> Any:
        return self.gw.provider_reversed("t", "refund_payment", ProviderReversal(
            reference=ref, target="pay_1", amount=amount, proof="a" * 64, **kw))

    def state(self, rid: str) -> RequestState:
        return self.gw.get("t", rid).state

    def kinds(self) -> list[str]:
        assert verify_chain(self.evidence.records("t"), self.evidence.payloads("t")).ok
        return [r.kind for r in self.evidence.records("t")]


@pytest.fixture
def s() -> Setup:
    return Setup()


def test_a_failed_refund_no_longer_counts_and_a_new_one_follows_the_policy(s: Setup) -> None:
    s.paid(300)
    assert s.ask(1900).decision.tier is Tier.ESCALATE  # more than is left
    rec = s.failed()
    assert rec.state is S.REVERSED_BY_PROVIDER and rec.result.reference == "ref_1" and not rec.result.ok
    again = s.ask(300)
    assert again.decision.tier is Tier.AUTO and not again.repeat
    assert s.gw.execute("t", again.decision.request_id, token=again.token, idempotency_key="second-key-1").ok


def test_the_original_call_repeated_later_says_it_failed_and_never_runs_again(s: Setup) -> None:
    rid = s.paid()
    s.failed()
    result = s.gw.execute("t", rid, token="whatever", idempotency_key=rid)
    assert not result.ok and result.error == "reversed by the provider" and s.provider.n == 1


@pytest.mark.parametrize("amount", [299.99, 3000, 0, None])
def test_another_amount_goes_to_a_person_and_still_counts(s: Setup, amount: float | None) -> None:
    rid = s.paid()
    assert s.failed(amount=amount).state is S.NEEDS_RECONCILIATION
    assert s.ask(300).repeat  # it holds its target again
    assert s.failed(amount=300).state is S.NEEDS_RECONCILIATION  # a second event can't settle what didn't add up
    assert "provider_reversal_mismatch" in s.kinds() and s.gw.suggest_outcomes("t") == []
    s.gw.reconcile("t", rid, happened=False, reviewer="maya", reason="checked the dashboard")
    assert s.state(rid) is S.FAILED


def test_a_mismatch_while_a_later_request_holds_the_target(s: Setup) -> None:
    rid = s.paid()
    later = s.ask(300)
    assert later.state is S.AWAITING_APPROVAL and s.failed(amount=1).state is S.NEEDS_RECONCILIATION
    assert s.state(later.decision.request_id) is S.AWAITING_APPROVAL
    assert s.gw.get("t", rid).exclusive_key is None
    s.gw.approve("t", later.decision.request_id, approver="maya", reason="ok")


def test_repeats_and_other_references_change_nothing(s: Setup) -> None:
    rid = s.paid()
    assert s.failed("ref_9") is None and s.failed("ref_9", key=rid) is None  # our reference is known: the key isn't enough
    assert s.gw.provider_reversed("t", "refund_payment", ProviderReversal(
        reference="ref_1", target="pay_2", amount=300, proof="p")) is None
    assert s.state(rid) is S.EXECUTED
    s.failed()
    n = len(s.kinds())
    assert s.failed().state is S.REVERSED_BY_PROVIDER and len(s.kinds()) == n


def test_an_old_failure_does_not_free_the_refund_made_after_it(s: Setup) -> None:
    s.paid()
    s.failed()
    second = s.paid()
    s.failed()
    assert s.state(second) is S.EXECUTED


def test_no_proof_or_no_policy_is_never_a_reversal(s: Setup) -> None:
    rid = s.paid()
    with pytest.raises(GatewayError, match="proof"):
        s.gw.provider_reversed("t", "refund_payment", ProviderReversal(reference="ref_1", target="pay_1", amount=300))
    assert s.gw.provider_reversed("t", "nothing", ProviderReversal(
        reference="ref_1", target="pay_1", amount=300, proof="p")) is None
    assert s.gw.provider_reversed("other", "refund_payment", ProviderReversal(
        reference="ref_1", target="pay_1", amount=300, proof="p")) is None
    assert s.state(rid) is S.EXECUTED


def test_an_unclear_refund_is_settled_by_its_key(s: Setup) -> None:
    s.provider.lost = True
    rid = s.paid()
    assert s.state(rid) is S.NEEDS_RECONCILIATION and s.failed("ref_x") is None
    assert s.failed("ref_x", key=rid).state is S.REVERSED_BY_PROVIDER


def test_news_that_overtakes_our_own_call_is_asked_to_wait(s: Setup) -> None:
    seen: list[type] = []

    def early(key: str) -> None:
        with pytest.raises(StillExecuting) as exc:
            s.failed(key=key)
        seen.append(exc.type)

    s.provider.inside = early
    rid = s.paid()
    assert seen and s.state(rid) is S.EXECUTED
    assert s.failed(key=rid).state is S.REVERSED_BY_PROVIDER  # sent again


def test_the_providers_own_status_lookup(s: Setup) -> None:
    rid = s.paid()
    assert s.gw.confirm_reversal("t", rid) is None and s.state(rid) is S.EXECUTED
    s.provider.said = ProviderReversal(reference="someone-elses", target="pay_1", amount=300)
    assert s.gw.confirm_reversal("t", rid) is None
    s.provider.said = ProviderReversal(reference="ref_1", target="pay_1", amount=300)
    rec = s.gw.confirm_reversal("t", rid)
    assert rec is not None and rec.state is S.REVERSED_BY_PROVIDER
    assert s.evidence.payloads("t")[s.evidence.records("t")[-1].seq]["source"] == "status_lookup"
    with pytest.raises(InvalidTransition):
        s.gw.confirm_reversal("t", rid)

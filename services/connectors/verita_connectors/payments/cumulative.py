"""How much has already been paid back on a payment or a fee, so small parts can't add up to too much.

Wraps the provider of a customer's facts and adds two of its own to `history`: what went back so far, and what is
left. The gateway asks when a request is decided and again right before the money moves.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal, InvalidOperation
from typing import Any

from verita_gateway import ContextProvider, DecisionRequest, RequestState, RequestStore

# Unknown or in flight: it may have been paid, so it counts until a person or the provider says otherwise.
MAYBE_PAID = frozenset({RequestState.EXECUTING, RequestState.NEEDS_RECONCILIATION})


@dataclass(frozen=True)
class PaidBack:
    """One refund in the provider's own record, in rupees. `key` is the idempotency key it was made with, if any."""

    amount: float
    key: str | None = None


@dataclass(frozen=True)
class CumulativeRule:
    target: str  # the argument naming what is paid back
    original: str  # the fact in `history` with the amount captured or charged
    so_far: str  # the facts added
    remaining: str
    amount: str = "amount"  # the argument with the amount, in the same unit as `original`


REFUNDS = CumulativeRule("payment_id", "payment_amount", "refunded_so_far", "refundable_remaining")
FEE_REVERSALS = CumulativeRule("fee_id", "fee_amount", "reversed_so_far", "reversible_remaining")


def _paise(value: Any) -> int:
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_UP))


class CumulativeFacts:
    """`provider_record` lists what the payment provider has refunded on a target, failed refunds left out. It must
    raise when it can't tell: the request is then escalated, or blocked if it was about to run.

    For the actions in `rules` this always answers, so a caller's `history` is never used. If `facts` knows nothing
    about the request, the original amount is unknown and the policy escalates."""

    def __init__(self, facts: ContextProvider, requests: RequestStore, rules: Mapping[str, CumulativeRule],
                 provider_record: Mapping[str, Callable[[str], Iterable[PaidBack]]] | None = None) -> None:
        self._facts, self._requests, self._rules = facts, requests, dict(rules)
        self._provider = dict(provider_record or {})

    def fresh_context(self, request: DecisionRequest) -> dict[str, Any] | None:
        base = self._facts.fresh_context(request)
        rule = self._rules.get(request.action)
        if rule is None:
            return base
        base = base or {}  # returning None would let the caller's own figures through
        history = {k: v for k, v in (base.get("history") or {}).items() if k not in {rule.so_far, rule.remaining}}
        target = request.args.get(rule.target)
        if target is not None:
            paid = self._paid_back(request, rule, str(target))
            history[rule.so_far] = paid / 100
            try:
                history[rule.remaining] = (_paise(history[rule.original]) - paid) / 100
            except (KeyError, InvalidOperation):  # original amount unknown: leave it out, and the policy escalates
                pass
        return {**base, "history": history}

    def _paid_back(self, request: DecisionRequest, rule: CumulativeRule, target: str) -> int:
        executed, maybe, maybe_keys = 0, 0, set()
        for rec in self._requests.for_target(request.tenant_id, request.action, rule.target, target,
                                             MAYBE_PAID | {RequestState.EXECUTED}):
            if rec.request.request_id == request.request_id:
                continue  # the one being decided or about to run
            amount = _paise(rec.request.args[rule.amount])
            if rec.state is RequestState.EXECUTED:
                executed += amount
            else:
                maybe += amount
                maybe_keys.add(rec.idempotency_key)
        # An unknown one is counted once, in full, whether or not the provider already shows it.
        record = self._provider.get(request.action, lambda _target: ())(target)
        provider = sum(_paise(r.amount) for r in record if r.key is None or r.key not in maybe_keys)
        return max(executed, provider) + maybe

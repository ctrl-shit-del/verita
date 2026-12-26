"""How much has already been paid back on a target, so small parts can't add up to too much.

A policy's action asks for this with `cumulative` (see `CumulativeRule`). The gateway then adds two facts to `history`
itself, whichever facts provider is set up: what went back so far, and what is left. Both are worked out when a
request is decided and again right before the money moves.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from typing import TYPE_CHECKING, Any

from .models import ActionSpec, DecisionRequest, RequestState

if TYPE_CHECKING:
    from .execution import RequestStore

# Unknown or in flight: it may have been paid, so it counts until a person or the provider says otherwise.
MAYBE_PAID = frozenset({RequestState.EXECUTING, RequestState.NEEDS_RECONCILIATION})


@dataclass(frozen=True)
class PaidBack:
    """One entry in the payment provider's own record, in the unit of the action's amount argument. `key` is the
    idempotency key it was made with, if any."""

    amount: float
    key: str | None = None


Record = Callable[[str, str], Iterable[PaidBack]]  # a connector's `paid_back(action, target)`


def _hundredths(value: Any) -> int:
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_UP))


def with_cumulative(facts: dict[str, Any], request: DecisionRequest, action: ActionSpec, requests: RequestStore,
                    record: Record | None) -> dict[str, Any]:
    """`facts` with the two cumulative ones in `history`. Figures already there can only make the result stricter: a
    tenant's own system may know of payments made elsewhere. Raises when something can't be read."""
    rule = action.cumulative
    target = request.args.get(rule.target) if rule else None
    if rule is None or target is None:  # a missing argument escalates by itself
        return facts
    known = dict(facts.get("history") or {})
    claimed_so_far, claimed_left = known.pop(rule.so_far, None), known.pop(rule.remaining, None)
    paid = _paid_back(request, action, str(target), requests, record)
    if claimed_so_far is not None:
        paid = max(paid, _hundredths(claimed_so_far))
    known[rule.so_far] = paid / 100
    if known.get(rule.original) is not None:  # otherwise what is left is unknown, and the policy escalates
        left = _hundredths(known[rule.original]) - paid
        known[rule.remaining] = (left if claimed_left is None else min(left, _hundredths(claimed_left))) / 100
    return {**facts, "history": known}


def _paid_back(request: DecisionRequest, action: ActionSpec, target: str, requests: RequestStore,
               record: Record | None) -> int:
    assert action.cumulative is not None and action.amount_arg is not None
    executed, maybe, maybe_keys = 0, 0, set()
    for rec in requests.for_target(request.tenant_id, action.name, action.cumulative.target, target,
                                   MAYBE_PAID | {RequestState.EXECUTED}):
        if rec.request.request_id == request.request_id:
            continue  # the one being decided or about to run
        amount = _hundredths(rec.request.args[action.amount_arg])
        if rec.state is RequestState.EXECUTED:
            executed += amount
        else:
            maybe += amount
            maybe_keys.add(rec.idempotency_key)
    # An unknown one is counted once, in full, whether or not the provider already shows it.
    shown = record(action.name, target) if record else ()
    provider = sum(_hundredths(r.amount) for r in shown if r.key is None or r.key not in maybe_keys)
    return max(executed, provider) + maybe

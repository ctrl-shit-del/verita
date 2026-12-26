from __future__ import annotations

import copy

import pytest
from gw_helpers import GOOD, POLICIES

from verita_gateway import PolicyError, Tier, compile_policy, load_policy_file, load_policy_text
from verita_gateway.policy import decimalize_expression, policy_from_dict


def ctx(**overrides: object) -> dict[str, object]:
    c = copy.deepcopy(GOOD)
    c["history"].update({"refunded_so_far": 0, "refundable_remaining": 100000,  # the gateway works these out
                         "reversed_so_far": 0, "reversible_remaining": 100000})
    for path, value in overrides.items():
        section, key = path.split("__")
        c[section][key] = value  # type: ignore[index]
    return c


@pytest.fixture(scope="module")
def fee():  # type: ignore[no-untyped-def]
    return load_policy_file(POLICIES / "cards" / "fee_reversal.yaml")


@pytest.fixture(scope="module")
def refund():  # type: ignore[no-untyped-def]
    return load_policy_file(POLICIES / "fintech" / "refund_payment.yaml")


def test_decimalize_leaves_string_literals_alone() -> None:
    assert decimalize_expression("a < 35 && s == '35' && t == \"7\"") == "a < 35.0 && s == '35' && t == \"7\""
    assert decimalize_expression("a.b2 < 10.5") == "a.b2 < 10.5"


def test_ported_fee_policy_auto_approves_small_first_reversal(fee) -> None:  # type: ignore[no-untyped-def]
    r = fee.evaluate({"amount": 29, "fee_type": "late", "fee_id": "fee_1"}, ctx())
    assert (r.clause_id, r.tier) == ("FR-4.2", Tier.AUTO)
    assert r.message == "Done. Your late fee of $29 has been reversed."


def test_decimal_amounts_work(fee) -> None:  # type: ignore[no-untyped-def]
    assert fee.evaluate({"amount": 29.5, "fee_type": "late", "fee_id": "fee_1"}, ctx()).tier == Tier.AUTO


@pytest.mark.parametrize(
    ("args", "overrides", "clause", "tier"),
    [
        ({"amount": 40, "fee_type": "late", "fee_id": "fee_1"}, {}, None, Tier.ESCALATE),
        ({"amount": 29, "fee_type": "late", "fee_id": "fee_1"}, {"history__fee_reversals_90d": 1}, "FR-4.3", Tier.ESCALATE),
        ({"amount": 29, "fee_type": "late", "fee_id": "fee_1"}, {"profile__standing": "delinquent"}, "FR-4.4", Tier.ESCALATE),
    ],
)
def test_fee_policy_escalations(fee, args, overrides, clause, tier) -> None:  # type: ignore[no-untyped-def]
    r = fee.evaluate(args, ctx(**overrides))
    assert (r.clause_id, r.tier) == (clause, tier)


def test_missing_required_args_escalate(fee) -> None:  # type: ignore[no-untyped-def]
    r = fee.evaluate({"fee_type": "late", "fee_id": "fee_1"}, ctx())
    assert r.tier == Tier.ESCALATE
    assert r.errors == ["missing:amount"]


def test_missing_context_fails_closed(fee) -> None:  # type: ignore[no-untyped-def]
    """Regression: a deny clause that cannot be evaluated must not be skipped.

    Without fail-closed handling, missing history would skip FR-4.3 and FR-4.2 would
    auto-approve the reversal.
    """
    c = ctx()
    del c["history"]["fee_reversals_90d"]  # type: ignore[attr-defined]
    r = fee.evaluate({"amount": 29, "fee_type": "late", "fee_id": "fee_1"}, c)
    assert r.tier == Tier.ESCALATE
    assert r.clause_id == "FR-4.3"
    assert r.errors


@pytest.mark.parametrize(
    ("amount", "overrides", "clause", "tier"),
    [
        (300, {}, "RF-4", Tier.AUTO),
        (300, {"history__refunds_30d": 1}, "RF-5", Tier.STEP_UP),
        (1500, {}, "RF-5", Tier.STEP_UP),
        (1500, {"history__payment_amount": 20000}, "RF-5", Tier.STEP_UP),
        (15000, {"history__payment_amount": 20000}, "RF-6", Tier.APPROVAL),
        (2500, {}, "RF-2", Tier.ESCALATE),
        (300, {"history__refunds_30d": 3}, "RF-3", Tier.ESCALATE),
    ],
)
def test_refund_golden_table(refund, amount, overrides, clause, tier) -> None:  # type: ignore[no-untyped-def]
    r = refund.evaluate({"payment_id": "pay_1", "amount": amount}, ctx(**overrides))
    assert (r.clause_id, r.tier) == (clause, tier)


def _doc(clauses: list[dict[str, object]], risk: str = "reversible") -> dict[str, object]:
    return {"id": "p", "version": "1", "action": {"name": "a", "risk_class": risk}, "clauses": clauses}


def test_static_check_rejects_duplicate_ids() -> None:
    with pytest.raises(PolicyError, match="Duplicate"):
        compile_policy(policy_from_dict(_doc([
            {"id": "A", "when": "args.x > 1", "tier": 0, "reason": "r"},
            {"id": "A", "when": "args.x > 2", "tier": 0, "reason": "r"},
        ])))


def test_static_check_rejects_unreachable_after_true() -> None:
    with pytest.raises(PolicyError, match="Unreachable"):
        compile_policy(policy_from_dict(_doc([
            {"id": "A", "when": True, "tier": 2, "reason": "r"},
            {"id": "B", "when": "args.x > 2", "tier": 0, "reason": "r"},
        ])))


def test_static_check_rejects_shadowed_condition() -> None:
    with pytest.raises(PolicyError, match="same condition"):
        compile_policy(policy_from_dict(_doc([
            {"id": "A", "when": "args.x > 2", "tier": 3, "reason": "r"},
            {"id": "B", "when": "args.x  >  2", "tier": 0, "reason": "r"},
        ])))


def test_static_check_rejects_invalid_expression() -> None:
    with pytest.raises(PolicyError, match="Invalid expression"):
        compile_policy(policy_from_dict(_doc([{"id": "A", "when": "args.x <", "tier": 0, "reason": "r"}])))


def test_tier_below_floor_is_a_warning() -> None:
    compiled = compile_policy(policy_from_dict(_doc(
        [{"id": "A", "when": "true", "tier": 0, "reason": "r"}], risk="credit_decision")))
    assert [i.severity for i in compiled.issues] == ["warning"]


def test_non_boolean_expression_fails_closed() -> None:
    compiled = compile_policy(policy_from_dict(_doc([{"id": "A", "when": "args.x + 1", "tier": 0, "reason": "r"}])))
    assert compiled.evaluate({"x": 1}, {}).tier == Tier.ESCALATE


# ---- the amount an action moves ------------------------------------------------------------
def money_policy(extra: str) -> str:
    return ("id: x\nversion: '1'\naction: {name: a, risk_class: money_movement, required_args: [total], "
            f"{extra}}}\ndefault_tier: 3\nclauses: []\n")


def test_amount_is_normalised_to_rupees() -> None:
    action = load_policy_text(money_policy("amount_arg: total, amount_unit: paise")).action
    assert action.moves_money and action.rupees({"total": 4_000_050}) == 40000.5
    assert load_policy_text(money_policy("amount_arg: total")).action.rupees({"total": 400}) == 400


@pytest.mark.parametrize("value", [None, "400", True, float("nan"), float("inf"), -5, [400]])
def test_an_amount_that_cannot_be_read_is_none_not_zero(value: object) -> None:
    assert load_policy_text(money_policy("amount_arg: total")).action.rupees({"total": value}) is None


@pytest.mark.parametrize("extra", ["amount_arg: other", "amount_arg: total, amount_unit: dollars"])
def test_a_wrong_amount_declaration_is_rejected(extra: str) -> None:
    with pytest.raises(PolicyError):
        load_policy_text(money_policy(extra))


@pytest.mark.parametrize("action", [
    "risk_class: money_movement, required_args: [x]", "risk_class: irreversible, required_args: [x]",
    "risk_class: reversible, required_args: [amount]", "risk_class: reversible, required_args: [amount_due]",
    "risk_class: reversible, required_args: [fee_paise]", "risk_class: reversible, required_args: [fee_rupees]",
    "risk_class: credit_decision, required_args: [limit]", "risk_class: credit_decision, required_args: [new_limit]"])
def test_an_action_with_money_in_it_must_say_which_argument(action: str) -> None:
    text = f"id: x\nversion: '1'\naction: {{name: a, {action}}}\nclauses: []\n"
    with pytest.raises(PolicyError, match="must declare amount_arg"):
        load_policy_text(text)
    old = load_policy_text(text, published=True)  # already in force: keep running, but nobody can read its amount
    assert old.needs_amount and old.action.rupees({"amount": 1, "limit": 1}) is None


@pytest.mark.parametrize("when", ["args.amount > 5", "args['cost_paise'] > 5"])
def test_an_amount_used_only_in_a_clause_counts_too(when: str) -> None:
    clause = {"id": "A", "when": when, "tier": 0, "reason": "r"}
    with pytest.raises(PolicyError, match="must declare amount_arg"):
        compile_policy(policy_from_dict(_doc([clause])))


def test_actions_without_money_need_no_amount() -> None:
    p = compile_policy(policy_from_dict(_doc([{"id": "A", "when": "args.body != ''", "tier": 0, "reason": "r"}])))
    assert not p.needs_amount

"""Policy packs: ordered clause tables with CEL conditions.

A policy is a YAML document:

    id: waive-charge
    version: "1.0"
    action: {name: waive_charge, risk_class: money_movement, required_args: [amount], amount_arg: amount}
    default_tier: 3
    clauses:
      - id: WC-1
        when: "args.amount <= 500 && history.waivers_30d == 0"
        tier: 0
        reason: "Small first waiver in 30 days."
        message: "Your charge of Rs ${amount} has been waived."

Clauses are evaluated in order; the first one that evaluates to true decides the policy
tier. A clause whose expression errors (for example a missing field) does not match and
the error is recorded, so missing data can only ever fall through to the default
(escalate), never to a looser tier.

Every number is treated as a decimal, in the data and in the expressions, so authors
never hit int-versus-double type errors.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any

import celpy
import yaml
from celpy.adapter import json_to_cel
from celpy.celtypes import BoolType
from celpy.evaluation import CELEvalError

from .models import (
    CLASS_FLOORS,
    ActionSpec,
    Clause,
    Policy,
    Tier,
    canonical_json,
    sha256_hex,
)


class PolicyError(ValueError):
    """Raised when a policy pack is invalid and must not be loaded."""


@dataclass(frozen=True)
class PolicyIssue:
    severity: str  # "error" or "warning"
    clause_id: str | None
    message: str


@dataclass
class ClauseResult:
    clause_id: str | None
    tier: Tier
    reason: str
    message: str
    errors: list[str] = field(default_factory=list)


_STRING_LITERAL = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")
_INT_LITERAL = re.compile(r"(?<![\w.])(\d+)(?![\w.])")
_ARG_IN_CLAUSE = re.compile(r"""\bargs(?:\.|\[\s*["'])([A-Za-z_]\w*)""")
_AMOUNT_LIKE = re.compile(r"amount.*|limit.*|.+_(?:amount|limit|paise|rupees)", re.IGNORECASE)
_MISSING_SENTINEL = "__missing__"


def decimalize_expression(expr: str) -> str:
    """Rewrite integer literals outside string literals as decimals (35 -> 35.0)."""
    parts = _STRING_LITERAL.split(expr)
    for i in range(0, len(parts), 2):  # even indexes are outside string literals
        parts[i] = _INT_LITERAL.sub(r"\1.0", parts[i])
    return "".join(parts)


def decimalize_data(value: Any) -> Any:
    """Convert every number (but not booleans) to float, recursively."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, dict):
        return {str(k): decimalize_data(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [decimalize_data(v) for v in value]
    return value


def _render(template: str, args: dict[str, Any]) -> str:
    safe = {k: _fmt(v) for k, v in args.items()}
    return Template(template).safe_substitute(safe)


def _fmt(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class CompiledPolicy:
    def __init__(self, policy: Policy, programs: list[Any], issues: list[PolicyIssue], source: str = ""):
        self.policy = policy
        self._programs = programs
        self.issues = issues
        self.source = source  # the YAML it was loaded from, when known

    @property
    def action(self) -> ActionSpec:
        return self.policy.action

    @property
    def needs_amount(self) -> bool:
        """Whether money is at stake. Then an approver's limit has to be checked, so an amount that can't be read is a
        reason to refuse, and the facts have to come from a source the gateway can check."""
        return self.action.amount_arg is not None or _handles_money(self.policy)

    @property
    def class_floor(self) -> Tier:
        return CLASS_FLOORS[self.policy.action.risk_class]

    def evaluate(self, args: dict[str, Any], context: dict[str, Any]) -> ClauseResult:
        missing = [a for a in self.policy.action.required_args if args.get(a) in (None, "")]
        if missing:
            return ClauseResult(
                clause_id=None,
                tier=Tier.ESCALATE,
                reason=f"Required arguments missing: {', '.join(missing)}.",
                message="",
                errors=[f"missing:{m}" for m in missing],
            )
        activation = json_to_cel(decimalize_data({**context, "args": args}))
        for clause, program in zip(self.policy.clauses, self._programs, strict=True):
            try:
                matched = program.evaluate(activation)
            except CELEvalError as exc:
                return self._fail_closed(clause.id, str(exc.args[0] if exc.args else exc))
            if isinstance(matched, CELEvalError):
                return self._fail_closed(clause.id, str(matched))
            if not isinstance(matched, bool | BoolType):
                return self._fail_closed(clause.id, f"expression returned {type(matched).__name__}, not a boolean")
            if bool(matched):
                return ClauseResult(
                    clause_id=clause.id,
                    tier=clause.tier,
                    reason=clause.reason,
                    message=_render(clause.message, args),
                )
        return ClauseResult(
            clause_id=None,
            tier=self.policy.default_tier,
            reason=self.policy.default_reason,
            message="",
        )

    @staticmethod
    def _fail_closed(clause_id: str, error: str) -> ClauseResult:
        # A clause that cannot be evaluated may be the one that should have blocked the
        # action, so skipping it could only ever loosen the outcome. Escalate instead.
        return ClauseResult(
            clause_id=clause_id,
            tier=Tier.ESCALATE,
            reason=f"Clause {clause_id} could not be evaluated ({error}); escalated for human review.",
            message="",
            errors=[f"{clause_id}: {error}"],
        )


def _handles_money(policy: Policy) -> bool:
    names = set(policy.action.required_args)
    for clause in policy.clauses:
        names.update(_ARG_IN_CLAUSE.findall(clause.when))
    return policy.action.moves_money or any(_AMOUNT_LIKE.fullmatch(n) for n in names)


def compile_policy(policy: Policy, *, published: bool = False) -> CompiledPolicy:
    """`published`: this version is already in force, so a missing amount_arg is a warning. Refusing to load it would
    stop every action of the tenant; instead its amount can't be read, so approvers with a limit are refused."""
    env = celpy.Environment()
    programs: list[Any] = []
    issues: list[PolicyIssue] = []
    seen_ids: set[str] = set()
    seen_when: dict[str, str] = {}
    always_true_at: str | None = None
    floor = CLASS_FLOORS[policy.action.risk_class]

    for clause in policy.clauses:
        if clause.id in seen_ids:
            issues.append(PolicyIssue("error", clause.id, "Duplicate clause id."))
        seen_ids.add(clause.id)

        try:
            programs.append(env.program(env.compile(decimalize_expression(clause.when))))
        except Exception as exc:  # CEL parse errors have several concrete types
            issues.append(PolicyIssue("error", clause.id, f"Invalid expression: {exc}"))
            programs.append(None)

        normalized = re.sub(r"\s+", " ", clause.when.strip())
        if always_true_at is not None:
            issues.append(
                PolicyIssue("error", clause.id, f"Unreachable: clause {always_true_at} always matches first.")
            )
        elif normalized in seen_when:
            prior = seen_when[normalized]
            issues.append(
                PolicyIssue("error", clause.id, f"Unreachable: same condition as clause {prior}, which wins.")
            )
        else:
            seen_when[normalized] = clause.id
        if normalized == "true":
            always_true_at = clause.id

        if clause.tier < floor:
            issues.append(
                PolicyIssue(
                    "warning",
                    clause.id,
                    f"Tier {int(clause.tier)} is below the {policy.action.risk_class.value} floor "
                    f"({int(floor)}); the floor will apply.",
                )
            )

    if policy.action.amount_arg is None and _handles_money(policy):
        issues.append(PolicyIssue("warning" if published else "error", None,
                                  "The action moves money or takes an amount, so it must declare amount_arg "
                                  "(and amount_unit if that isn't rupees)."))

    if any(i.severity == "error" for i in issues):
        detail = "; ".join(f"{i.clause_id}: {i.message}" if i.clause_id else i.message
                           for i in issues if i.severity == "error")
        raise PolicyError(f"Policy {policy.id}@{policy.version} rejected: {detail}")
    return CompiledPolicy(policy, programs, issues)


def policy_from_dict(doc: dict[str, Any]) -> Policy:
    try:
        action = ActionSpec(
            name=doc["action"]["name"],
            risk_class=doc["action"]["risk_class"],
            description=doc["action"].get("description", ""),
            required_args=tuple(doc["action"].get("required_args", ())),
            exclusive_on=tuple(doc["action"].get("exclusive_on", ())),
            amount_arg=doc["action"].get("amount_arg"),
            amount_unit=doc["action"].get("amount_unit", "rupees"),
            cumulative=doc["action"].get("cumulative"),
        )
        clauses = tuple(
            Clause(
                id=c["id"],
                when=str(c["when"]).lower() if isinstance(c["when"], bool) else str(c["when"]),
                tier=Tier(int(c["tier"])),
                reason=c["reason"],
                message=c.get("message", ""),
            )
            for c in doc.get("clauses", [])
        )
        return Policy(
            id=doc["id"],
            version=str(doc["version"]),
            action=action,
            clauses=clauses,
            default_tier=Tier(int(doc.get("default_tier", Tier.ESCALATE))),
            default_reason=doc.get("default_reason", "No clause matched; escalated for human review."),
            content_hash=sha256_hex(canonical_json(doc)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(f"Malformed policy document: {exc}") from exc


def load_policy_text(text: str, origin: str = "policy", *, published: bool = False) -> CompiledPolicy:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyError(f"{origin}: invalid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise PolicyError(f"{origin}: expected a mapping at the top level")
    compiled = compile_policy(policy_from_dict(doc), published=published)
    compiled.source = text
    return compiled


def load_policy_file(path: str | Path) -> CompiledPolicy:
    return load_policy_text(Path(path).read_text(encoding="utf-8"), str(path))


class PolicyRegistry:
    """Active policies for one tenant, keyed by action name."""

    def __init__(self) -> None:
        self._by_action: dict[str, CompiledPolicy] = {}

    def add(self, compiled: CompiledPolicy) -> None:
        self._by_action[compiled.action.name] = compiled

    def get(self, action: str) -> CompiledPolicy | None:
        return self._by_action.get(action)

    def actions(self) -> list[ActionSpec]:
        return [p.action for p in self._by_action.values()]

    @classmethod
    def from_directory(cls, path: str | Path) -> PolicyRegistry:
        reg = cls()
        for file in sorted(Path(path).glob("*.yaml")):
            reg.add(load_policy_file(file))
        return reg

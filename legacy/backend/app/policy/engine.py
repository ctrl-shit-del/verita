from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from app.adapter.core import get_reversal_count
from app.models import Account, PolicyDecision, ServiceRequest


class PolicyEngine:
    """
    Deterministic decision service.

    This module is intentionally free of LLM calls. It reads versioned YAML rules and emits
    machine-readable PolicyDecision objects with clause-specific rationale.
    """

    def __init__(self, policy_dir: str | Path):
        self.policy_dir = Path(policy_dir)
        self.rules = self._load_rules()

    def _load_rules(self) -> dict[str, dict[str, Any]]:
        loaded: dict[str, dict[str, Any]] = {}
        for path in self.policy_dir.glob("*.yaml"):
            with path.open("r", encoding="utf-8") as f:
                doc = yaml.safe_load(f)
            loaded[doc["intent"]] = doc
        return loaded

    def decide(
        self,
        request: ServiceRequest,
        account: Account,
        intent_confidence: float,
        recent_duplicate: bool = False,
    ) -> PolicyDecision:
        if recent_duplicate:
            return self._escalate(
                request,
                account,
                intent_confidence,
                "Escalated under global clause G.1: repeat request for same account and intent inside the short-window duplicate guard.",
                [{"clause": "G.1", "passed": False, "detail": "duplicate request guard tripped"}],
            )

        policy = self.rules.get(request.intent)
        if not policy or request.intent == "other":
            return self._escalate(
                request,
                account,
                intent_confidence,
                "Escalated under routing clause R.0: no servicing policy exists for the classified intent.",
                [{"clause": "R.0", "passed": False, "detail": "unsupported intent"}],
            )

        if request.intent == "fee_reversal":
            return self._fee_reversal(policy, request, account, intent_confidence)
        if request.intent == "replacement_card":
            return self._replacement_card(policy, request, account, intent_confidence)
        if request.intent == "credit_limit_increase":
            return self._credit_limit(policy, request, account, intent_confidence)

        return self._escalate(request, account, intent_confidence, "Escalated: no exact policy clause matched.", [])

    def _fee_reversal(self, policy, request, account, intent_confidence):
        amount = _float(request.entities.get("amount"))
        count_recent = get_reversal_count(account.id, policy["rules"]["trailing_window_days"])
        checks = [
            {"clause": "FR-4.1", "passed": amount is not None, "detail": "amount is required"},
            {"clause": "FR-4.2", "passed": amount is not None and amount < policy["rules"]["max_auto_amount"], "detail": f"amount {amount} < {policy['rules']['max_auto_amount']}"},
            {"clause": "FR-4.3", "passed": count_recent == 0, "detail": f"{count_recent} prior reversals in trailing {policy['rules']['trailing_window_days']} days"},
            {"clause": "FR-4.4", "passed": account.standing == "good", "detail": f"standing is {account.standing}"},
        ]
        if all(c["passed"] for c in checks):
            return PolicyDecision(
                request_id=request.id,
                action="approve",
                rationale=f"Approved under fee reversal policy {policy['version']} clause FR-4.2: amount ${amount:.2f} is below $35, no reversal in trailing 90 days, and account is in good standing.",
                policy_id=policy["intent"],
                policy_version=policy["version"],
                matched_clause="FR-4.2",
                intent_confidence=intent_confidence,
                policy_match_confidence=1.0,
                intent=request.intent,
                tier=0,
                account_id=account.id,
                entities=request.entities,
                checks=checks,
                execution_required=True,
            )
        return self._escalate(
            request,
            account,
            intent_confidence,
            f"Escalated under fee reversal policy {policy['version']} clause FR-9.1: exact auto-approval match failed.",
            checks,
        )

    def _replacement_card(self, policy, request, account, intent_confidence):
        reason = request.entities.get("reason")
        checks = [
            {"clause": "RC-2.1", "passed": account.standing == "good", "detail": f"standing is {account.standing}"},
            {"clause": "RC-2.2", "passed": reason in policy["rules"]["accepted_reasons"], "detail": f"reason is {reason}"},
        ]
        if all(c["passed"] for c in checks):
            return PolicyDecision(
                request_id=request.id,
                action="approve",
                rationale=f"Approved under replacement card policy {policy['version']} clause RC-2.2: eligible replacement reason '{reason}' requires step-up verification before execution.",
                policy_id=policy["intent"],
                policy_version=policy["version"],
                matched_clause="RC-2.2",
                intent_confidence=intent_confidence,
                policy_match_confidence=1.0,
                intent=request.intent,
                tier=1,
                account_id=account.id,
                entities=request.entities,
                checks=checks,
                execution_required=False,
                step_up_required=True,
            )
        return self._escalate(request, account, intent_confidence, f"Escalated under replacement card policy {policy['version']} clause RC-8.1: exact replacement-card rule match failed.", checks)

    def _credit_limit(self, policy, request, account, intent_confidence):
        requested_limit = _int(request.entities.get("requested_limit"))
        checks = [
            {"clause": "CLI-5.1", "passed": requested_limit is not None, "detail": "requested limit is required"},
            {"clause": "CLI-5.2", "passed": account.standing == "good", "detail": f"standing is {account.standing}"},
            {"clause": "CLI-5.3", "passed": requested_limit is not None and requested_limit <= account.credit_limit * policy["rules"]["max_multiplier"], "detail": f"requested {requested_limit}, current {account.credit_limit}"},
            {"clause": "CLI-5.4", "passed": account.tenure_years >= policy["rules"]["min_tenure_years"], "detail": f"tenure {account.tenure_years} years"},
        ]
        approved = all(c["passed"] for c in checks)
        action = "draft_approve" if approved else "draft_deny"
        notice = None if approved else "Draft adverse action notice: We are unable to approve the requested credit line increase based on account standing, tenure, or requested exposure relative to current credit limit. Human review required before any final notice."
        return PolicyDecision(
            request_id=request.id,
            action=action,
            rationale=f"Drafted under credit limit policy {policy['version']} clause CLI-5.0: Tier 2 is propose-only and awaits human confirmation.",
            policy_id=policy["intent"],
            policy_version=policy["version"],
            matched_clause="CLI-5.0",
            intent_confidence=intent_confidence,
            policy_match_confidence=1.0 if requested_limit is not None else 0.0,
            intent=request.intent,
            tier=2,
            account_id=account.id,
            entities=request.entities,
            checks=checks,
            adverse_action_notice=notice,
            execution_required=False,
        )

    def _escalate(self, request, account, intent_confidence, rationale, checks):
        return PolicyDecision(
            request_id=request.id,
            action="escalate",
            rationale=rationale,
            policy_id=request.intent if request.intent in self.rules else "none",
            policy_version="none" if request.intent not in self.rules else self.rules[request.intent]["version"],
            matched_clause=checks[0]["clause"] if checks else "none",
            intent_confidence=intent_confidence,
            policy_match_confidence=0.0,
            intent=request.intent,
            tier=3,
            account_id=account.id,
            entities=request.entities,
            checks=checks,
            execution_required=False,
        )


def _parse_date(value: str):
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def _float(value):
    try:
        return float(value)
    except Exception:
        return None


def _int(value):
    try:
        return int(float(value))
    except Exception:
        return None

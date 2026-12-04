from __future__ import annotations

import json
from datetime import datetime

from app.adapter.core import MockCoreBankingAdapter
from app.db import connect
from app.ledger.service import LedgerService
from app.models import PolicyDecision, ServiceRequest, TrustEvaluation
from app.notification.service import NotificationService


class ExecutionOrchestrator:
    """
    Coordinates execution only. It does not decide eligibility.

    Tier 0, Tier 1 after step-up, and /ops/review approval all call this same method.
    """

    def __init__(self):
        self.adapter = MockCoreBankingAdapter()
        self.ledger = LedgerService()
        self.notifications = NotificationService()

    def execute(self, request: ServiceRequest, decision: PolicyDecision, trust: TrustEvaluation, source: str = "system") -> dict:
        required_fields = {
            "fee_reversal": ["amount"],
            "replacement_card": ["reason"],
            "credit_limit_increase": ["requested_limit"],
        }
        if decision.intent in required_fields:
            missing = [f for f in required_fields[decision.intent] if decision.entities.get(f) is None]
            if missing:
                status = "needs clarification"
                result = {"success": False, "error": f"missing required entity field: {missing[0]}", "timestamp": datetime.utcnow().isoformat()}
                self.notifications.send(decision.account_id, request.id, "Your request is missing required details and cannot be processed.")
                entry = self.ledger.append(decision, trust, action_taken="blocked_validation", result=status)
                with connect() as conn:
                    conn.execute(
                        "UPDATE requests SET status = ?, resolved_at = ? WHERE id = ?",
                        (status, datetime.utcnow().isoformat(), request.id),
                    )
                return {"execution": result, "ledger_entry": entry, "source": source}

        result = None
        action_taken = "none"
        try:
            if decision.action == "draft_deny":
                result = {"success": True, "transaction_id": None, "timestamp": datetime.utcnow().isoformat(), "notice": decision.adverse_action_notice}
                action_taken = "confirm_deny_recommendation"
                status = "rejected"
                message = "Your credit limit increase request was reviewed. A decision notice has been prepared in the portal."
                self.notifications.send(decision.account_id, request.id, message)
                entry = self.ledger.append(decision, trust, action_taken=action_taken, result=status)
                with connect() as conn:
                    conn.execute(
                        "UPDATE requests SET status = ?, tier = ?, resolved_at = ? WHERE id = ?",
                        (status, decision.tier, datetime.utcnow().isoformat(), request.id),
                    )
                return {"execution": result, "ledger_entry": entry, "source": source}
            if decision.intent == "fee_reversal":
                result = self.adapter.reverse_fee(decision.account_id, decision.entities)
                action_taken = "reverse_fee"
            elif decision.intent == "replacement_card":
                result = self.adapter.issue_replacement_card(decision.account_id, decision.entities)
                action_taken = "issue_replacement_card"
            elif decision.intent == "credit_limit_increase":
                result = self.adapter.adjust_credit_limit(decision.account_id, decision.entities)
                action_taken = "adjust_credit_limit"
            else:
                raise ValueError("unsupported execution intent")
            status = "executed"
            message = f"Your {decision.intent.replace('_', ' ')} request was completed. Evidence was recorded in the audit ledger."
            self.notifications.send(decision.account_id, request.id, message)
        except Exception as exc:
            status = "failed"
            result = {"success": False, "error": str(exc), "timestamp": datetime.utcnow().isoformat()}
            self.notifications.send(decision.account_id, request.id, f"Your servicing request could not be completed and was submitted for review.")

        entry = self.ledger.append(decision, trust, action_taken=action_taken, result=status)
        with connect() as conn:
            conn.execute(
                "UPDATE requests SET status = ?, tier = ?, resolved_at = ? WHERE id = ?",
                (status, decision.tier, datetime.utcnow().isoformat(), request.id),
            )
        return {"execution": result, "ledger_entry": entry, "source": source}

    def submit_for_review(self, request: ServiceRequest, decision: PolicyDecision, trust: TrustEvaluation, case_file: dict, status: str = "pending") -> None:
        with connect() as conn:
            conn.execute(
                "INSERT INTO pending_human(service_request_id, decision, trust_evaluation, status, timestamp) VALUES (?, ?, ?, ?, ?)",
                (request.id, decision.model_dump_json(), trust.model_dump_json(), status, datetime.utcnow().isoformat()),
            )
            conn.execute(
                "INSERT INTO escalations(case_file, timestamp) VALUES (?, ?)",
                (json.dumps(case_file, default=str), datetime.utcnow().isoformat()),
            )
            conn.execute("UPDATE requests SET status = ?, tier = ? WHERE id = ?", ("pending", decision.tier, request.id))
        self.notifications.reviewer_alert(request.id, "This simulates the Teams/email alert a real reviewer would receive.")

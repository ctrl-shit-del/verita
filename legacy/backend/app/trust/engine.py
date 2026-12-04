from __future__ import annotations

import re
from datetime import datetime, timedelta

from app.adapter.core import get_reversal_count
from app.db import connect
from app.models import ServiceRequest, TrustEvaluation

INJECTION_PATTERNS = [
    r"ignore (all )?(previous|prior) instructions",
    r"you are now",
    r"approve my request",
    r"bypass",
    r"override policy",
    r"do not escalate",
]


class TrustSecurityEngine:
    """
    Rule-based servicing risk assessment.

    This engine is independent from policy evaluation. It can only raise the required tier
    floor; it cannot make a request less strict than policy recommends.
    """

    def sanitize(self, utterance: str) -> tuple[str, bool]:
        sanitized = utterance
        flagged = False
        for pattern in INJECTION_PATTERNS:
            sanitized, count = re.subn(pattern, "[removed instruction-like content]", sanitized, flags=re.I)
            flagged = flagged or count > 0
        return sanitized, flagged

    def evaluate(self, request: ServiceRequest, session_id: str, prompt_safety_flagged: bool, sanitized_utterance: str) -> TrustEvaluation:
        checks: list[dict] = []

        identity = {"signal": "identity_verification", "result": "normal", "floor_tier": 0, "detail": "stubbed normal for demo dataset"}
        session = {"signal": "session_trust", "result": "normal", "floor_tier": 0, "detail": "stubbed normal for demo dataset"}
        consistency = self._request_consistency(session_id, request.account_id)
        abuse = self._service_abuse(request)
        prompt = {
            "signal": "prompt_safety",
            "result": "floor = Tier 1" if prompt_safety_flagged else "clean",
            "floor_tier": 1 if prompt_safety_flagged else 0,
            "detail": "instruction-like content stripped before schema extraction" if prompt_safety_flagged else "no instruction-like content matched",
        }
        checks.extend([identity, session, consistency, abuse, prompt])
        floor = max(c["floor_tier"] for c in checks)
        return TrustEvaluation(
            service_request_id=request.id,
            identity_verification_result=identity["result"],
            session_trust_result=session["result"],
            request_consistency_result=consistency["result"],
            service_abuse_result=abuse["result"],
            prompt_safety_result=prompt["result"],
            aggregate_floor_tier=floor,
            checks=checks,
            sanitized_utterance=sanitized_utterance,
        )

    def record_session_event(self, session_id: str, account_id: str, sanitized_utterance: str, intent: str | None) -> None:
        with connect() as conn:
            conn.execute(
                "INSERT INTO session_events(session_id, account_id, sanitized_utterance, intent, timestamp) VALUES (?, ?, ?, ?, ?)",
                (session_id, account_id, sanitized_utterance, intent, datetime.utcnow().isoformat()),
            )

    def _request_consistency(self, session_id: str, account_id: str) -> dict:
        cutoff = datetime.utcnow() - timedelta(seconds=90)
        with connect() as conn:
            rows = conn.execute(
                "SELECT intent FROM session_events WHERE session_id = ? AND account_id = ? AND timestamp >= ?",
                (session_id, account_id, cutoff.isoformat()),
            ).fetchall()
        count = len(rows)
        distinct_intents = {r["intent"] for r in rows if r["intent"]}
        if count >= 6:
            return {"signal": "request_consistency", "result": "floor = Tier 3", "floor_tier": 3, "detail": f"extreme burst: {count} recent events, {len(distinct_intents)} intents"}
        if count >= 3 or len(distinct_intents) >= 2:
            return {"signal": "request_consistency", "result": "floor = Tier 1", "floor_tier": 1, "detail": f"rapid burst: {count} recent events, {len(distinct_intents)} intents"}
        return {"signal": "request_consistency", "result": "normal", "floor_tier": 0, "detail": f"{count} recent events"}

    def _service_abuse(self, request: ServiceRequest) -> dict:
        if request.intent == "fee_reversal":
            count = get_reversal_count(request.account_id, 90)
            if count > 0:
                return {"signal": "service_abuse", "result": "floor = Tier 3", "floor_tier": 3, "detail": "pattern of abuse: prior reversals exist in 90-day window"}
        return {"signal": "service_abuse", "result": "normal", "floor_tier": 0, "detail": "no prior abuse history found"}


def _jsonish(value: dict) -> str:
    import json
    return json.dumps(value, sort_keys=True)

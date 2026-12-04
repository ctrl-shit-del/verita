from __future__ import annotations

import re
from datetime import datetime


FIXED_ENTITY_SCHEMAS = {
    "fee_reversal": {"fee_type": "string", "amount": "number", "transaction_date": "date"},
    "replacement_card": {"reason": "lost|stolen|damaged", "delivery_speed": "standard|expedited"},
    "credit_limit_increase": {"requested_limit": "integer", "reason": "string"},
    "other": {},
}


def extract_entities(intent: str, utterance: str) -> dict:
    """
    Schema-fixed extraction boundary.

    In a live API-backed variant, this is the only place an LLM/tool-call belongs. The
    returned shape is constrained by FIXED_ENTITY_SCHEMAS and is the only input passed to
    the deterministic policy engine.
    """
    text = utterance.lower()
    if intent == "fee_reversal":
        return {
            "fee_type": _fee_type(text),
            "amount": _money(text),
            "transaction_date": _date_hint(text),
        }
    if intent == "replacement_card":
        return {
            "reason": _replacement_reason(text),
            "delivery_speed": "expedited" if any(w in text for w in ["urgent", "overnight", "expedite", "rush"]) else "standard",
        }
    if intent == "credit_limit_increase":
        return {
            "requested_limit": _money(text),
            "reason": _reason(text),
        }
    return {}


def _money(text: str):
    numeric = re.search(r"\$?\b(\d{2,6})(?:\.\d{1,2})?\b", text.replace(",", ""))
    if numeric:
        return float(numeric.group(1))
    words = {
        "twenty nine": 29, "thirty": 30, "thirty five": 35, "fifty": 50,
        "five thousand": 5000, "ten thousand": 10000, "fifteen thousand": 15000,
    }
    for phrase, value in words.items():
        if phrase in text:
            return value
    return None


def _fee_type(text: str) -> str:
    if "late" in text:
        return "late_fee"
    if "annual" in text:
        return "annual_fee"
    if "cash advance" in text:
        return "cash_advance_fee"
    return "service_fee"


def _date_hint(text: str) -> str:
    if "yesterday" in text:
        return "yesterday"
    if "today" in text:
        return datetime.utcnow().date().isoformat()
    return "recent"


def _replacement_reason(text: str):
    for reason in ["stolen", "lost", "damaged"]:
        if reason in text:
            return reason
    return None


def _reason(text: str) -> str:
    if "travel" in text:
        return "travel"
    if "purchase" in text:
        return "large_purchase"
    return "customer_request"

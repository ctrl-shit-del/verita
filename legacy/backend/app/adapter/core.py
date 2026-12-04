from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import uuid4

from app.db import connect
from app.models import Account


class MockCoreBankingAdapter:
    def get_account_profile(self, account_id: str) -> Account:
        with connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            raise ValueError("account not found")
        return Account(
            id=row["id"],
            customer_name=row["customer_name"],
            card_type=row["card_type"],
            tenure_years=row["tenure_years"],
            standing=row["standing"],
            credit_limit=row["credit_limit"],
            current_balance=row["current_balance"],
            fee_reversal_history=json.loads(row["fee_reversal_history"]),
        )

    def reverse_fee(self, account_id: str, params: dict) -> dict:
        account = self.get_account_profile(account_id)
        history = list(account.fee_reversal_history)
        history.append(datetime.utcnow().date().isoformat())
        with connect() as conn:
            conn.execute("UPDATE accounts SET fee_reversal_history = ? WHERE id = ?", (json.dumps(history), account_id))
        return {"success": True, "transaction_id": f"FEE-{uuid4().hex[:10]}", "timestamp": datetime.utcnow().isoformat(), "params": params}

    def adjust_credit_limit(self, account_id: str, params: dict) -> dict:
        requested_limit = int(params["requested_limit"])
        with connect() as conn:
            conn.execute("UPDATE accounts SET credit_limit = ? WHERE id = ?", (requested_limit, account_id))
        return {"success": True, "transaction_id": f"CLI-{uuid4().hex[:10]}", "timestamp": datetime.utcnow().isoformat(), "params": params}

    def issue_replacement_card(self, account_id: str, params: dict) -> dict:
        return {"success": True, "transaction_id": f"CARD-{uuid4().hex[:10]}", "timestamp": datetime.utcnow().isoformat(), "params": params}

def get_reversal_count(account_id: str, window_days: int) -> int:
    adapter = MockCoreBankingAdapter()
    account = adapter.get_account_profile(account_id)
    cutoff = datetime.utcnow() - timedelta(days=window_days)
    count = 0
    for d in account.fee_reversal_history:
        try:
            dt = datetime.fromisoformat(d)
            if dt >= cutoff:
                count += 1
        except Exception:
            pass
    return count

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from app.db import connect
from app.models import LedgerEntry, PolicyDecision, TrustEvaluation

GENESIS_HASH = "0" * 64


def canonical_decision(decision: dict[str, Any]) -> str:
    return json.dumps(decision, sort_keys=True, separators=(",", ":"), default=str)


def compute_hash(prior_hash: str, decision: dict[str, Any]) -> str:
    payload = prior_hash + canonical_decision(decision)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LedgerService:
    def append(self, decision: PolicyDecision, trust_evaluation: TrustEvaluation | None = None, action_taken: str | None = None, result: str | None = None) -> LedgerEntry:
        decision_dict = decision.model_dump(mode="json")
        trust_dict = trust_evaluation.model_dump(mode="json") if trust_evaluation else None
        evidence = {"decision": decision_dict, "trust_evaluation": trust_dict, "action_taken": action_taken, "result": result}
        with connect() as conn:
            prev = conn.execute("SELECT hash FROM ledger ORDER BY id DESC LIMIT 1").fetchone()
            prior_hash = prev["hash"] if prev else GENESIS_HASH
            row_hash = compute_hash(prior_hash, evidence)
            ts = datetime.utcnow().isoformat()
            cur = conn.execute(
                """
                INSERT INTO ledger(service_request_id, policy_decision_id, trust_evaluation_id, action_taken, result, decision, trust_evaluation, prior_hash, hash, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (decision.request_id, decision.id, trust_evaluation.id if trust_evaluation else None, action_taken, result, canonical_decision(decision_dict), canonical_decision(trust_dict) if trust_dict else None, prior_hash, row_hash, ts),
            )
            return LedgerEntry(id=cur.lastrowid, service_request_id=decision.request_id, policy_decision_id=decision.id, trust_evaluation_id=trust_evaluation.id if trust_evaluation else None, action_taken=action_taken, result=result, decision=decision_dict, trust_evaluation=trust_dict, prior_hash=prior_hash, hash=row_hash, timestamp=datetime.fromisoformat(ts))

    def list_entries(self) -> list[LedgerEntry]:
        with connect() as conn:
            rows = conn.execute("SELECT * FROM ledger ORDER BY id ASC").fetchall()
        return [
            LedgerEntry(id=r["id"], decision=json.loads(r["decision"]), prior_hash=r["prior_hash"], hash=r["hash"], timestamp=datetime.fromisoformat(r["timestamp"]))
            if "service_request_id" not in r.keys() else
            LedgerEntry(
                id=r["id"],
                service_request_id=r["service_request_id"],
                policy_decision_id=r["policy_decision_id"],
                trust_evaluation_id=r["trust_evaluation_id"],
                action_taken=r["action_taken"],
                result=r["result"],
                decision=json.loads(r["decision"]),
                trust_evaluation=json.loads(r["trust_evaluation"]) if r["trust_evaluation"] else None,
                prior_hash=r["prior_hash"],
                hash=r["hash"],
                timestamp=datetime.fromisoformat(r["timestamp"]),
            )
            for r in rows
        ]

    def tamper(self, entry_id: int, rationale: str | None = None, amount: float | None = None) -> None:
        with connect() as conn:
            row = conn.execute("SELECT decision FROM ledger WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                raise ValueError("ledger entry not found")
            decision = json.loads(row["decision"])
            if rationale is not None:
                decision["rationale"] = rationale
            if amount is not None:
                decision.setdefault("entities", {})["amount"] = amount
            conn.execute("UPDATE ledger SET decision = ? WHERE id = ?", (canonical_decision(decision), entry_id))

    def verify(self) -> dict[str, Any]:
        entries = self.list_entries()
        prior = GENESIS_HASH
        results = []
        ok = True
        first_break = None
        for entry in entries:
            evidence = {"decision": entry.decision, "trust_evaluation": entry.trust_evaluation, "action_taken": entry.action_taken, "result": entry.result}
            expected = compute_hash(prior, evidence)
            prior_ok = entry.prior_hash == prior
            hash_ok = entry.hash == expected
            entry_ok = prior_ok and hash_ok
            if not entry_ok and first_break is None:
                first_break = entry.id
            ok = ok and entry_ok
            results.append({
                "id": entry.id,
                "stored_hash": entry.hash,
                "expected_hash": expected,
                "stored_prior_hash": entry.prior_hash,
                "expected_prior_hash": prior,
                "ok": entry_ok,
                "prior_ok": prior_ok,
                "hash_ok": hash_ok,
            })
            prior = entry.hash
        return {"ok": ok, "first_break": first_break, "entries": results}

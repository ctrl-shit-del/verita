from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.adapter.core import MockCoreBankingAdapter
from app.conversation.classifier import classify_intent
from app.conversation.graph import ConversationPipeline
from app.db import connect
from app.ledger.service import LedgerService
from app.models import ChatIn, PolicyDecision, ServiceRequest, TrustEvaluation
from app.orchestrator.service import ExecutionOrchestrator

router = APIRouter()
pipeline = ConversationPipeline()
ledger = LedgerService()
adapter = MockCoreBankingAdapter()
orchestrator = ExecutionOrchestrator()


@router.post("/chat")
def chat(body: ChatIn):
    try:
        return pipeline.run(body.account_id, body.utterance, body.clarification, session_id=body.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/step-up/{request_id}/confirm")
def confirm_step_up(request_id: str):
    request, decision, trust = _load_artifacts(request_id)
    return orchestrator.execute(request, decision, trust, source="step_up")


@router.post("/requests/{request_id}/submit-review")
def submit_for_review(request_id: str):
    request, decision, trust = _load_artifacts(request_id)
    case = pipeline.case_file(request, decision, "Customer submitted the policy-backed recommendation for review.")
    case["trust_evaluation"] = trust.model_dump(mode="json")
    orchestrator.submit_for_review(request, decision, trust, case, status="pending")
    return {"ok": True, "message": "Submitted for review"}


@router.post("/requests/{request_id}/cancel")
def cancel_review(request_id: str):
    with connect() as conn:
        conn.execute("UPDATE requests SET status = ?, resolved_at = ? WHERE id = ?", ("cancelled", datetime.utcnow().isoformat(), request_id))
    return {"ok": True, "message": "Request cancelled"}


@router.post("/ops/review/{case_id}/approve")
def reviewer_approve(case_id: int):
    row = _pending_row(case_id)
    request, decision, trust = _load_artifacts(row["service_request_id"])
    result = orchestrator.execute(request, decision, trust, source="reviewer_approval")
    with connect() as conn:
        conn.execute("UPDATE pending_human SET status = ? WHERE id = ?", ("approved", case_id))
    return result


@router.post("/ops/review/{case_id}/reject")
def reviewer_reject(case_id: int):
    row = _pending_row(case_id)
    request, decision, trust = _load_artifacts(row["service_request_id"])
    with connect() as conn:
        conn.execute("UPDATE pending_human SET status = ? WHERE id = ?", ("rejected", case_id))
        conn.execute("UPDATE requests SET status = ?, resolved_at = ? WHERE id = ?", ("rejected", datetime.utcnow().isoformat(), request.id))
    pipeline.orchestrator.notifications.send(request.account_id, request.id, "Your servicing request was reviewed and was not approved for execution.")
    entry = ledger.append(decision, trust, action_taken="reviewer_reject", result="rejected")
    return {"ok": True, "ledger_entry": entry}


@router.get("/ledger")
def list_ledger():
    return ledger.list_entries()


@router.get("/ledger/verify")
def verify_ledger():
    return ledger.verify()


class TamperIn(BaseModel):
    entry_id: int
    rationale: str | None = "Tampered historical rationale for demo"
    amount: float | None = None


@router.post("/ledger/tamper")
def tamper_ledger(body: TamperIn):
    ledger.tamper(body.entry_id, body.rationale, body.amount)
    return {"ok": True, "message": "Historical entry edited without recomputing hash. Verify chain to detect the break."}


@router.get("/pending-human")
def pending_human():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM pending_human ORDER BY id DESC").fetchall()
    return [{"id": r["id"], "service_request_id": r["service_request_id"], "decision": json.loads(r["decision"]), "trust_evaluation": json.loads(r["trust_evaluation"]), "status": r["status"], "timestamp": r["timestamp"], "label": "Awaiting human confirmation — execution reuses the same adapter path shown in Tier 0/1."} for r in rows]


@router.get("/escalations")
def escalations():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM escalations ORDER BY id DESC").fetchall()
    return [{"id": r["id"], "case_file": json.loads(r["case_file"]), "timestamp": r["timestamp"]} for r in rows]


@router.get("/accounts")
def accounts():
    with connect() as conn:
        rows = conn.execute("SELECT id, customer_name, card_type, tenure_years, standing, credit_limit, current_balance, fee_reversal_history FROM accounts ORDER BY id LIMIT 50").fetchall()
    return [dict(r) for r in rows]


@router.get("/accounts/{account_id}/timeline")
def timeline(account_id: str):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM requests WHERE account_id = ? ORDER BY timestamp DESC LIMIT 50",
            (account_id,),
        ).fetchall()
        notes = conn.execute(
            "SELECT * FROM notifications WHERE account_id IN (?, 'ops-review') ORDER BY timestamp DESC LIMIT 50",
            (account_id,),
        ).fetchall()
    return {
        "requests": [dict(r) | {"entities": json.loads(r["entities"])} for r in rows],
        "notifications": [dict(n) for n in notes],
    }


@router.get("/ops/review")
def ops_review():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM pending_human ORDER BY id DESC").fetchall()
        accounts = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM accounts").fetchall()}
        requests = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM requests").fetchall()}
    cases = []
    for r in rows:
        req = requests.get(r["service_request_id"], {})
        acct = accounts.get(req.get("account_id"), {})
        cases.append({
            "id": r["id"],
            "status": r["status"],
            "timestamp": r["timestamp"],
            "customer": acct,
            "request": req | {"entities": json.loads(req.get("entities", "{}")) if req else {}},
            "decision": json.loads(r["decision"]),
            "trust_evaluation": json.loads(r["trust_evaluation"]),
            "reviewer_notification": "This simulates the Teams/email alert a real reviewer would receive.",
        })
    return cases


def _pending_row(case_id: int):
    with connect() as conn:
        row = conn.execute("SELECT * FROM pending_human WHERE id = ?", (case_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="review case not found")
    return row


def _load_artifacts(request_id: str):
    with connect() as conn:
        req_row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        dec_row = conn.execute("SELECT decision FROM policy_decisions WHERE service_request_id = ? ORDER BY timestamp DESC LIMIT 1", (request_id,)).fetchone()
        trust_row = conn.execute("SELECT evaluation FROM trust_evaluations WHERE service_request_id = ? ORDER BY timestamp DESC LIMIT 1", (request_id,)).fetchone()
    if not req_row or not dec_row or not trust_row:
        raise HTTPException(status_code=404, detail="request artifacts not found")
    request = ServiceRequest(
        id=req_row["id"],
        account_id=req_row["account_id"],
        intent=req_row["intent"],
        entities=json.loads(req_row["entities"]),
        tier=req_row["tier"],
        status=req_row["status"],
        raw_utterance=req_row["raw_utterance"],
        timestamp=datetime.fromisoformat(req_row["timestamp"]),
        resolved_at=datetime.fromisoformat(req_row["resolved_at"]) if req_row["resolved_at"] else None,
    )
    decision = PolicyDecision.model_validate_json(dec_row["decision"])
    trust = TrustEvaluation.model_validate_json(trust_row["evaluation"])
    return request, decision, trust

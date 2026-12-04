from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict

try:
    from langgraph.graph import END, StateGraph
except Exception:  # pragma: no cover - keeps demo runnable if dependency is missing
    END = "__end__"
    StateGraph = None

from app.adapter.core import MockCoreBankingAdapter
from app.conversation.classifier import classify_intent
from app.conversation.extractor import extract_entities
from app.db import connect
from app.ledger.service import LedgerService
from app.models import ChatOut, PolicyDecision, ServiceRequest, TrustEvaluation
from app.orchestrator.service import ExecutionOrchestrator
from app.policy.engine import PolicyEngine
from app.trust.engine import TrustSecurityEngine


class VeritaState(TypedDict, total=False):
    account_id: str
    session_id: str
    utterance: str
    sanitized_utterance: str
    prompt_safety_flagged: bool
    intent: str
    intent_confidence: float
    candidates: list[dict]
    clarification_question: str | None
    request: ServiceRequest
    decision: PolicyDecision
    execution: dict[str, Any] | None
    ledger_entry: Any
    trust_evaluation: TrustEvaluation
    final_tier: int
    case_file: dict[str, Any] | None
    reply: str


class ConversationPipeline:
    def __init__(self):
        root = Path(__file__).resolve().parents[2]
        self.adapter = MockCoreBankingAdapter()
        self.policy = PolicyEngine(root / "policies")
        self.ledger = LedgerService()
        self.trust = TrustSecurityEngine()
        self.orchestrator = ExecutionOrchestrator()
        self.graph = self._compile_graph()

    def run(self, account_id: str, utterance: str, clarification: str | None = None, session_id: str = "demo-session") -> ChatOut:
        combined = utterance if not clarification else f"{utterance}. Clarification: {clarification}"
        state = {"account_id": account_id, "utterance": combined, "session_id": session_id}
        if self.graph:
            final = self.graph.invoke(state)
        else:
            final = self._run_fallback(state)
        return ChatOut(
            request=final["request"],
            decision=final["decision"],
            reply=final["reply"],
            execution=final.get("execution"),
            ledger_entry=final.get("ledger_entry"),
            trust_evaluation=final.get("trust_evaluation"),
            final_tier=final.get("final_tier"),
            clarification_question=final.get("clarification_question"),
            case_file=final.get("case_file"),
        )

    def _compile_graph(self):
        if StateGraph is None:
            return None
        graph = StateGraph(VeritaState)
        graph.add_node("intent_retrieval", self.intent_retrieval)
        graph.add_node("confidence_gate", self.confidence_gate)
        graph.add_node("entity_extraction", self.entity_extraction)
        graph.add_node("policy_call", self.policy_call)
        graph.add_node("trust_assessment", self.trust_assessment)
        graph.add_node("combine_tiers", self.combine_tiers)
        graph.add_node("execute_or_queue", self.execute_or_queue)
        graph.add_node("respond", self.respond)
        graph.set_entry_point("intent_retrieval")
        graph.add_edge("intent_retrieval", "confidence_gate")
        graph.add_conditional_edges("confidence_gate", self.after_gate, {"extract": "entity_extraction", "done": "respond"})
        graph.add_edge("entity_extraction", "policy_call")
        graph.add_edge("policy_call", "trust_assessment")
        graph.add_edge("trust_assessment", "combine_tiers")
        graph.add_edge("combine_tiers", "execute_or_queue")
        graph.add_edge("execute_or_queue", "respond")
        graph.add_edge("respond", END)
        return graph.compile()

    def _run_fallback(self, state):
        for step in [self.intent_retrieval, self.confidence_gate]:
            state = step(state)
        if self.after_gate(state) == "extract":
            for step in [self.entity_extraction, self.policy_call, self.trust_assessment, self.combine_tiers, self.execute_or_queue, self.respond]:
                state = step(state)
        else:
            state = self.respond(state)
        return state

    def intent_retrieval(self, state: VeritaState) -> VeritaState:
        sanitized, flagged = self.trust.sanitize(state["utterance"])
        state["sanitized_utterance"] = sanitized
        state["prompt_safety_flagged"] = flagged
        result = classify_intent(sanitized)
        state["intent"] = result.intent
        state["intent_confidence"] = result.confidence
        state["candidates"] = result.candidates
        self.trust.record_session_event(state["session_id"], state["account_id"], sanitized, result.intent)
        return state

    def confidence_gate(self, state: VeritaState) -> VeritaState:
        confidence = state["intent_confidence"]
        if confidence < 0.55:
            req = ServiceRequest(account_id=state["account_id"], intent=state["intent"], entities={}, raw_utterance=state["utterance"], tier=3)
            decision = PolicyDecision(
                request_id=req.id,
                action="escalate",
                rationale="Escalated under confidence gate CG-1: intent confidence below 0.55, so entity extraction was skipped.",
                policy_version="confidence_gate_v1",
                intent_confidence=confidence,
                policy_match_confidence=0.0,
                intent=state["intent"],
                tier=3,
                account_id=state["account_id"],
                entities={},
                checks=[{"clause": "CG-1", "passed": False, "detail": f"intent_confidence={confidence}"}],
            )
            state["request"] = req
            state["decision"] = decision
            trust = self.trust.evaluate(req, state["session_id"], state.get("prompt_safety_flagged", False), state.get("sanitized_utterance", state["utterance"]))
            state["trust_evaluation"] = trust
            self._persist_request_decision_trust(req, decision, trust)
            state["case_file"] = self.case_file(req, decision, "Low-confidence utterance was escalated before extraction.")
        elif confidence < 0.75:
            req = ServiceRequest(account_id=state["account_id"], intent=state["intent"], entities={}, raw_utterance=state["utterance"], tier=3)
            decision = PolicyDecision(
                request_id=req.id,
                action="escalate",
                rationale="Clarification required under confidence gate CG-2: intent confidence between 0.55 and 0.75.",
                policy_version="confidence_gate_v1",
                intent_confidence=confidence,
                policy_match_confidence=0.0,
                intent=state["intent"],
                tier=3,
                account_id=state["account_id"],
                entities={},
                checks=[{"clause": "CG-2", "passed": False, "detail": f"intent_confidence={confidence}"}],
            )
            state["request"] = req
            state["decision"] = decision
            trust = self.trust.evaluate(req, state["session_id"], state.get("prompt_safety_flagged", False), state.get("sanitized_utterance", state["utterance"]))
            state["trust_evaluation"] = trust
            self._persist_request_decision_trust(req, decision, trust)
            state["clarification_question"] = "Do you mean a fee reversal, replacement card, or credit limit increase?"
        return state

    def after_gate(self, state: VeritaState) -> str:
        return "extract" if state["intent_confidence"] >= 0.75 else "done"

    def entity_extraction(self, state: VeritaState) -> VeritaState:
        entities = extract_entities(state["intent"], state["sanitized_utterance"])
        req = ServiceRequest(account_id=state["account_id"], intent=state["intent"], entities=entities, raw_utterance=state["utterance"])
        state["request"] = req
        with connect() as conn:
            conn.execute(
                "INSERT INTO requests(id, account_id, intent, entities, tier, status, raw_utterance, timestamp, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (req.id, state["account_id"], req.intent, json.dumps(req.entities, sort_keys=True), req.tier, req.status, req.raw_utterance, req.timestamp.isoformat(), None),
            )
        return state

    def policy_call(self, state: VeritaState) -> VeritaState:
        account = self.adapter.get_account_profile(state["account_id"])
        state["decision"] = self.policy.decide(state["request"], account, state["intent_confidence"], recent_duplicate=False)
        return state

    def trust_assessment(self, state: VeritaState) -> VeritaState:
        trust = self.trust.evaluate(state["request"], state["session_id"], state.get("prompt_safety_flagged", False), state.get("sanitized_utterance", state["utterance"]))
        state["trust_evaluation"] = trust
        return state

    def combine_tiers(self, state: VeritaState) -> VeritaState:
        decision = state["decision"]
        trust = state["trust_evaluation"]
        policy_tier = decision.tier
        decision.policy_recommended_tier = policy_tier
        final_tier = max(policy_tier, trust.aggregate_floor_tier)
        decision.tier = final_tier
        state["final_tier"] = final_tier
        if final_tier == 3:
            decision.action = "escalate"
            decision.execution_required = False
            decision.step_up_required = False

        if final_tier == 2:
            decision.execution_required = False
            decision.step_up_required = False
            if decision.action == "approve":
                decision.action = "draft_approve"
        elif final_tier == 1:
            decision.execution_required = False
            decision.step_up_required = True
        elif final_tier == 0:
            decision.execution_required = decision.action == "approve"

        if policy_tier >= trust.aggregate_floor_tier:
            if final_tier == 3:
                decision.rationale += " Trust evaluation confirmed no additional concerns."
        else:
            fired = [f"{c['signal']}: {c['detail']}" for c in trust.checks if c["floor_tier"] == trust.aggregate_floor_tier]
            signals_str = ", ".join(fired) if fired else "security signals"
            decision.rationale = f"Policy alone would have recommended Tier {policy_tier}. The Trust & Security Engine raised the required tier to {trust.aggregate_floor_tier} due to {signals_str} via max(policy={policy_tier}, trust={trust.aggregate_floor_tier})."

        self._persist_request_decision_trust(state["request"], decision, trust)
        return state

    def execute_or_queue(self, state: VeritaState) -> VeritaState:
        decision = state["decision"]
        execution = None
        request = state["request"]
        trust = state["trust_evaluation"]
        if decision.action == "approve" and decision.tier == 0:
            result = self.orchestrator.execute(request, decision, trust, source="tier0")
            execution = result["execution"]
            state["ledger_entry"] = result["ledger_entry"]
        elif decision.action == "approve" and decision.tier == 1:
            # Wait for mocked step-up endpoint before execution/ledger write.
            pass
        elif decision.tier == 2:
            # The customer-facing drawer asks whether to submit for review. No execution here.
            with connect() as conn:
                conn.execute("UPDATE requests SET status = ?, tier = ? WHERE id = ?", ("awaiting_customer_submit_confirmation", 2, request.id))
            request.status = "awaiting_customer_submit_confirmation"
        elif decision.action == "escalate":
            state["case_file"] = self.case_file(state["request"], decision, "Policy or confidence gate prevented autonomous servicing.")
            self.orchestrator.submit_for_review(request, decision, trust, state["case_file"], status="pending")
        state["execution"] = execution
        return state

    def respond(self, state: VeritaState) -> VeritaState:
        decision = state["decision"]
        if state.get("clarification_question"):
            state["reply"] = "I need one bounded clarification before this can proceed."
        elif decision.action == "approve" and decision.tier == 0:
            state["reply"] = "Approved and executed. The decision was written to the audit ledger."
        elif decision.action == "approve" and decision.tier == 1:
            state["reply"] = "Approved by policy. Step-up verification is required before the replacement card is issued."
        elif decision.tier == 2:
            state["reply"] = "This request requires review by a Zenith Card specialist. Would you like me to submit this request for review?"
        else:
            state["reply"] = "This request was submitted for review with a structured case file."
        return state

    def _recent_duplicate(self, account_id: str, intent: str, current_request_id: str) -> bool:
        cutoff = datetime.utcnow() - timedelta(minutes=5)
        with connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM requests WHERE account_id = ? AND intent = ? AND id != ? AND timestamp >= ?",
                (account_id, intent, current_request_id, cutoff.isoformat()),
            ).fetchone()
        return bool(row and row[0] > 0)

    def case_file(self, request: ServiceRequest, decision: PolicyDecision, summary: str) -> dict[str, Any]:
        return {
            "request_id": request.id,
            "account_id": decision.account_id,
            "classified_intent": decision.intent,
            "intent_confidence": decision.intent_confidence,
            "extracted_entities": request.entities,
            "policy_checks": decision.checks,
            "trust_evaluation": decision.model_dump(mode="json") if False else None,
            "flags": [c for c in decision.checks if not c.get("passed")],
            "summary": summary,
            "rationale": decision.rationale,
        }

    def _persist_request_decision_trust(self, request: ServiceRequest, decision: PolicyDecision, trust: TrustEvaluation) -> None:
        with connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO requests(id, account_id, intent, entities, tier, status, raw_utterance, timestamp, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request.id, request.account_id, request.intent, json.dumps(request.entities, sort_keys=True), decision.tier, request.status, request.raw_utterance, request.timestamp.isoformat(), None),
            )
            conn.execute(
                "UPDATE requests SET tier = ?, status = ? WHERE id = ?",
                (decision.tier, request.status, request.id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO policy_decisions(id, service_request_id, decision, timestamp) VALUES (?, ?, ?, ?)",
                (decision.id, request.id, decision.model_dump_json(), datetime.utcnow().isoformat()),
            )
            conn.execute(
                "INSERT OR REPLACE INTO trust_evaluations(id, service_request_id, evaluation, timestamp) VALUES (?, ?, ?, ?)",
                (trust.id, request.id, trust.model_dump_json(), trust.timestamp.isoformat()),
            )

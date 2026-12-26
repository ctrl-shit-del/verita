"""Agent runtime: a bounded tool-calling loop around a model provider.

Bounds per customer message: max model steps, max tool calls, wall-clock budget and
token budget. Running out of any of them hands the conversation to a human with a ticket
instead of looping or guessing.

Customer-visible text about actions and tickets comes from templates (decision messages
and the ticket line), never from the model, so a model cannot promise an outcome that did
not happen or invent a ticket number.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import claimcheck
from .provider import ModelProvider, ProviderError, Usage, time_limit
from .toolbox import OUTCOME_UNKNOWN, Session, Toolbox, TurnEvents, tool_result_block

DEFAULT_SYSTEM = (
    "You are {company}'s customer service assistant. You can search the help centre, look up this customer's "
    "own records, propose account actions, and open tickets for the team.\n"
    "Rules:\n"
    "- For any change to the customer's account, call propose_action. Do not state outcomes, amounts or "
    "statuses yourself; the system tells the customer.\n"
    "- Answer policy and how-to questions only from search_knowledge results. If nothing fits, say you are not "
    "sure and offer the team.\n"
    "- Ask one short question if something you need is missing.\n"
    "- If the customer asks for a person, is upset after a failed attempt, or you cannot help, call create_ticket "
    "with a clear summary and honest urgency, impact and frustration scores.\n"
    "- You are an AI assistant; say so if asked. Never ask for passwords, card numbers or OTPs."
)

FALLBACK = "I'm not able to help with that here, so I'm passing it to our team."
UNSURE = ("I'm not sure our help articles cover that exactly, so I don't want to guess. "
          "I can pass it to our team to confirm.")
NO_CHANGE = "I haven't made any change to your account. I can pass this to our team if you'd like."

# Words that claim something happened. A model reply containing one is only shown when an
# action actually executed in the same turn; otherwise it is replaced. Tenants can extend it.
DEFAULT_OUTCOME_CLAIMS = re.compile(
    r"\b(done|approved|processed|completed|credited|reversed|cancell?ed|issued|sent|returned|waived|"
    r"updated|changed|transferred|paid)\b", re.IGNORECASE)


@dataclass
class AgentReply:
    text: str
    citations: list[dict[str, str]] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    ticket: dict[str, Any] | None = None
    pending: list[str] = field(default_factory=list)
    steps: int = 0
    tool_calls: int = 0
    usage: Usage = field(default_factory=Usage)
    handed_off: bool = False
    rejected_calls: list[str] = field(default_factory=list)
    dropped_claims: list[dict[str, str]] = field(default_factory=list)
    provider_error: str | None = None  # status/code only; the customer sees the handoff message


class AgentRuntime:
    def __init__(self, provider: ModelProvider, toolbox: Toolbox, *, company: str = "the company",
                 system_prompt: str = DEFAULT_SYSTEM, max_steps: int = 8, max_tool_calls: int = 12,
                 time_budget_s: float = 30.0, token_budget: int = 60_000,
                 outcome_claims: re.Pattern[str] = DEFAULT_OUTCOME_CLAIMS,
                 commitments: tuple[str, ...] = (),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.provider = provider
        self.commitments = claimcheck.DEFAULT_COMMITMENTS + tuple(commitments)
        self.toolbox = toolbox
        self.system = system_prompt.format(company=company)
        self.max_steps = max_steps
        self.max_tool_calls = max_tool_calls
        self.time_budget_s = time_budget_s
        self.token_budget = token_budget
        self.outcome_claims = outcome_claims
        self.clock = clock

    def handle(self, session: Session, text: str) -> AgentReply:
        events = TurnEvents()
        usage = Usage()
        session.messages.append({"role": "user", "content": text})
        start = self.clock()
        steps = calls = 0
        final_text = ""
        exhausted = False
        provider_error: str | None = None

        tools = self.toolbox.specs_for(session)
        while True:
            if steps >= self.max_steps or self.clock() - start > self.time_budget_s or \
                    usage.input_tokens + usage.output_tokens > self.token_budget:
                exhausted = True
                break
            steps += 1
            try:
                with time_limit(self.time_budget_s - (self.clock() - start)):
                    turn = self.provider.complete(self.system, session.messages, tools)
            except ProviderError as exc:  # the model is down: a person takes over, the customer isn't left hanging
                provider_error = str(exc)
                exhausted = True
                break
            usage.add(turn.usage)
            blocks: list[dict[str, Any]] = []
            if turn.text:
                blocks.append({"type": "text", "text": turn.text})
            blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in turn.tool_calls]
            session.messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            if not turn.tool_calls:
                final_text = turn.text.strip()
                break
            results = []
            for call in turn.tool_calls:
                calls += 1
                if calls > self.max_tool_calls:
                    exhausted = True
                    results.append(tool_result_block(call, {"error": "tool budget exhausted"}, True))
                    continue
                result, is_error = self.toolbox.run(call, session, events)
                results.append(tool_result_block(call, result, is_error))
            session.messages.append({"role": "user", "content": results})
            if exhausted:
                break

        if exhausted and not session.handed_off:
            self.toolbox.ensure_ticket(session, events, "The assistant was unavailable." if provider_error else
                                       "Assistant could not finish within its limits.")
            session.handed_off = True

        text = self._compose(final_text, events, exhausted)
        return AgentReply(
            text=text, citations=[] if UNSURE in text else events.citations,
            dropped_claims=events.dropped_claims, decisions=events.decisions, ticket=events.ticket,
            pending=list(session.pending), steps=steps, tool_calls=calls, usage=usage,
            handed_off=session.handed_off, rejected_calls=events.rejected_calls, provider_error=provider_error,
        )

    def resume(self, session: Session, request_id: str, token: str) -> AgentReply:
        """Finish an action after the customer verified or a human approved."""
        action = session.pending.pop(request_id, None)
        if action is None:
            return AgentReply(text="There's nothing waiting on that request.")
        gw = self.toolbox.gateway
        result = gw.execute(session.tenant_id, request_id, token=token, idempotency_key=request_id,
                            connector=self.toolbox.connectors.get(action))
        rec = gw.get(session.tenant_id, request_id)
        text = (rec.decision.completion_message if result.ok
                else OUTCOME_UNKNOWN if result.outcome_unknown else FALLBACK)
        session.tried.append(f"{action} after verification/approval -> {rec.state.value}")
        return AgentReply(text=text, decisions=[{"request_id": request_id, "action": action,
                                                 "tier": int(rec.decision.tier), "state": rec.state.value,
                                                 "customer_message": text}])

    def _grounded(self, model_text: str, events: TurnEvents) -> str:
        """Keep only sentences the retrieved passages support; never relay an unbacked policy claim."""
        report = claimcheck.check(model_text, events.sources, self.commitments)
        events.dropped_claims += [{"sentence": v.sentence, "reason": v.reason, "source": v.source_id or ""}
                                  for v in report.dropped]
        if not report.dropped:
            return model_text
        if report.supported_claims == 0:
            return UNSURE
        return report.kept_text

    def _compose(self, model_text: str, events: TurnEvents, exhausted: bool) -> str:
        parts: list[str] = []
        if events.decisions or events.notices:
            parts += [d["customer_message"] for d in events.decisions if d["customer_message"]]
            parts += events.notices
        elif exhausted:
            parts.append(FALLBACK)
        elif events.rejected_calls:
            # The model tried something outside its box; don't relay whatever it says next.
            parts.append(NO_CHANGE)
        elif model_text and self.outcome_claims.search(model_text):
            # Nothing executed this turn, so any claim that something happened is false.
            parts.append(NO_CHANGE)
        elif model_text and events.sources:
            parts.append(self._grounded(model_text, events))
        elif model_text:
            parts.append(model_text)
        if events.ticket and events.ticket.get("ticket_id"):
            t = events.ticket
            if t.get("updated"):
                parts.append(f"I've added this to your ticket {t['ticket_id']}.")
            else:
                eta = f" You can expect a reply {t['expected_reply']}." if t.get("expected_reply") else ""
                parts.append(f"I've opened ticket {t['ticket_id']} with our team, so you won't need to repeat "
                             f"yourself.{eta}")
        return " ".join(dict.fromkeys(p.strip() for p in parts if p.strip())) or FALLBACK

"""The tools the model can call, and the rules around them.

What the model can and cannot do:
- It reads only the current customer's records; it cannot name another customer.
- It proposes actions; the gateway decides. It never sees decision tokens.
- It can't ask for an action that handles money unless the tenant's governed setting allows it. The gateway enforces it.
- Policy facts come from the customer directory, not from the model's arguments.
- Ticket requester, customer value and repeat-contact counts come from systems of record.
- Unknown tools, unknown arguments and missing arguments are rejected.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from verita_connectors.helpdesk import HelpdeskConnector, TicketBrief
from verita_connectors.helpdesk import Priority as TicketPriority
from verita_gateway import AssistantRefused, Connector, DecisionRequest, Gateway, RequestState, Tier
from verita_gateway.models import new_id

from .directory import CustomerDirectory
from .knowledge import Hit
from .priority import Signals, prioritize
from .provider import MALFORMED, Message, ToolCall, ToolSpec

OUTCOME_UNKNOWN = ("I can't confirm yet whether that went through, so our team is checking it. Please don't send the "
                   "request again; we'll update you.")
DEFAULT_SLA = {1: "within 1 hour", 2: "within 4 hours", 3: "within 1 business day", 4: "within 2 business days"}

TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("search_knowledge", "Search the company's help articles and policies. Cite what you use.",
             {"query": {"type": "string"}}, ("query",)),
    ToolSpec("get_customer", "Get the current customer's profile and recent records.", {}),
    ToolSpec("list_open_tickets", "List the current customer's open support tickets.", {}),
    ToolSpec("propose_action",
             "Propose an account action for the current customer. The policy engine decides whether it runs now, "
             "needs verification, needs human approval, or goes to the team. Never tell the customer an outcome "
             "yourself; the system writes that message.",
             {"action": {"type": "string"}, "args": {"type": "object"},
              "description": {"type": "string", "description": "One line: what the customer asked for."}},
             ("action", "args", "description")),
    ToolSpec("create_ticket",
             "Open (or update) a ticket for the human team with a structured brief. Use when you cannot resolve "
             "the request or the customer asks for a person.",
             {"subject": {"type": "string"}, "summary": {"type": "string"},
              "requests": {"type": "array", "items": {"type": "string"}},
              "urgency": {"type": "number", "minimum": 0, "maximum": 1},
              "impact": {"type": "number", "minimum": 0, "maximum": 1},
              "frustration": {"type": "number", "minimum": 0, "maximum": 1},
              "flags": {"type": "array", "items": {"type": "string", "enum": [
                  "legal_threat", "safety", "security", "fraud", "money_at_risk"]}},
              "suggested_next_step": {"type": "string"}},
             ("subject", "summary")),
    ToolSpec("handoff", "Hand the conversation to a human now.", {"reason": {"type": "string"}}, ("reason",)),
)
TOOL_BY_NAME = {t.name: t for t in TOOLS}


@dataclass(frozen=True)
class ToolReply:
    """What a host tool gives back: facts for the model, and the exact words the customer sees."""

    data: dict[str, Any]
    customer_message: str


@dataclass
class Session:
    tenant_id: str
    customer_id: str
    channel: str = "widget"
    session_id: str = field(default_factory=lambda: new_id("ses"))
    messages: list[Message] = field(default_factory=list)
    action_times: list[float] = field(default_factory=list)
    tried: list[str] = field(default_factory=list)
    pending: dict[str, str] = field(default_factory=dict)  # request_id -> action
    ticket_id: str | None = None
    handed_off: bool = False


@dataclass(frozen=True)
class HostTool:
    """A tool the host application adds. `handler(session, **arguments)` returns a ToolReply.

    The customer always gets `customer_message`, a template the host fills in, never the model's words.
    Host tools are not a way around the gateway: anything that changes an account is still proposed as an
    action. Take the customer from the session; the arguments come from the model and prove nothing.
    """

    spec: ToolSpec
    handler: Callable[..., ToolReply]


class KnowledgeSearch(Protocol):
    """KnowledgeBase (keyword) or HybridRetriever (keyword + vector) both satisfy this."""

    def search(self, query: str, *, k: int = 3, public_only: bool = True, min_score: float = 0.0) -> list[Hit]: ...


@dataclass
class TurnEvents:
    decisions: list[dict[str, Any]] = field(default_factory=list)
    ticket: dict[str, Any] | None = None
    citations: list[dict[str, str]] = field(default_factory=list)
    sources: list[tuple[str, str]] = field(default_factory=list)  # (chunk id, text) shown to the model
    dropped_claims: list[dict[str, str]] = field(default_factory=list)
    rejected_calls: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)  # customer messages from host tools


class ToolError(Exception):
    pass


_TYPES: dict[str, type | tuple[type, ...]] = {"string": str, "number": (int, float), "integer": int, "object": dict,
                                              "array": list, "boolean": bool}


def _matches(value: Any, schema: dict[str, Any]) -> bool:
    """The part of JSON Schema that keeps a wrong-typed argument from reaching a tool."""
    kind = schema.get("type")
    if kind in {"number", "integer"} and isinstance(value, bool):
        return False
    if kind in _TYPES and not isinstance(value, _TYPES[kind]):
        return False
    return kind != "array" or "items" not in schema or all(_matches(v, schema["items"]) for v in value)


class Toolbox:
    def __init__(self, *, gateway: Gateway, directory: CustomerDirectory, helpdesk: HelpdeskConnector,
                 knowledge: KnowledgeSearch, allowed_actions: set[str], connectors: dict[str, Connector] | None = None,
                 priority_weights: dict[str, float] | None = None, sla: dict[int, str] | None = None,
                 burst_window_s: float = 90.0, burst_limit: int = 3, host_tools: Sequence[HostTool] = (),
                 clock: Callable[[], float] = time.time) -> None:  # wall clock: persisted across restarts
        self.gateway = gateway
        self.directory = directory
        self.helpdesk = helpdesk
        self.knowledge = knowledge
        self.allowed_actions = allowed_actions
        self.connectors = connectors or {}
        self.priority_weights = priority_weights
        self.sla = sla or DEFAULT_SLA
        self.burst_window_s = burst_window_s
        self.burst_limit = burst_limit
        self.clock = clock
        self.host_tools: dict[str, HostTool] = {}
        for tool in host_tools:
            if tool.spec.name in TOOL_BY_NAME or tool.spec.name in self.host_tools:
                raise ValueError(f"a tool named '{tool.spec.name}' already exists")
            self.host_tools[tool.spec.name] = tool

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return (*TOOLS, *(t.spec for t in self.host_tools.values()))

    def specs_for(self, session: Session) -> tuple[ToolSpec, ...]:
        """The tools with the actions this tenant allows spelled out, from its active policies."""
        lines, names = [], []
        for name in sorted(self.allowed_actions):
            try:
                allowed = self.gateway.assistant_may(session.tenant_id, name)
                policy = self.gateway.policy(session.tenant_id, name) if allowed else None
            except Exception:  # unreadable governance state: don't advertise actions that would only escalate
                policy = None
            if policy is not None:
                names.append(name)
                lines.append(f"- {name}({', '.join(policy.action.required_args)}): {policy.action.description}")
        base = TOOL_BY_NAME["propose_action"]
        if not names:
            return tuple(t for t in self.specs if t is not base)
        action = ToolSpec(base.name, f"{base.description}\nAvailable actions and their args:\n" + "\n".join(lines),
                          {**base.parameters, "action": {"type": "string", "enum": names}}, base.required)
        return tuple(action if t is base else t for t in self.specs)

    def run(self, call: ToolCall, session: Session, events: TurnEvents) -> tuple[dict[str, Any], bool]:
        try:
            self._validate(call)
            if (host := self.host_tools.get(call.name)) is not None:
                return self._run_host(host, call, session, events), False
            handler = getattr(self, f"_tool_{call.name}")
            result: dict[str, Any] = handler(session, events, **call.input)
            return result, False
        except ToolError as exc:
            events.rejected_calls.append(f"{call.name}: {exc}")
            return {"error": str(exc)}, True

    @staticmethod
    def _run_host(tool: HostTool, call: ToolCall, session: Session, events: TurnEvents) -> dict[str, Any]:
        try:
            reply = tool.handler(session, **call.input)
        except ToolError:
            raise
        except Exception as exc:  # type only: the message could hold personal data
            raise ToolError(f"failed ({type(exc).__name__})") from None
        events.notices.append(reply.customer_message)
        return {**reply.data, "customer_message": reply.customer_message}

    def _validate(self, call: ToolCall) -> None:
        if isinstance(call.input, dict) and MALFORMED in call.input:
            raise ToolError("arguments were not a valid JSON object")
        host = self.host_tools.get(call.name)
        spec = host.spec if host else TOOL_BY_NAME.get(call.name)
        if spec is None:
            raise ToolError(f"unknown tool '{call.name}'")
        if not isinstance(call.input, dict):
            raise ToolError("arguments must be an object")
        extra = set(call.input) - set(spec.parameters)
        if extra:
            raise ToolError(f"unexpected arguments: {', '.join(sorted(extra))}")
        missing = [r for r in spec.required if r not in call.input]
        if missing:
            raise ToolError(f"missing arguments: {', '.join(missing)}")
        for name, value in call.input.items():
            if not _matches(value, spec.parameters[name]):
                raise ToolError(f"argument '{name}' has the wrong type")

    # ---- read tools --------------------------------------------------------------------
    def _tool_search_knowledge(self, session: Session, events: TurnEvents, query: str) -> dict[str, Any]:
        hits = self.knowledge.search(query, public_only=True)
        for h in hits:
            cite = {"id": h.chunk.id, "title": h.chunk.title, "source": h.chunk.source}
            if cite not in events.citations:
                events.citations.append(cite)
            if (h.chunk.id, h.chunk.text) not in events.sources:
                events.sources.append((h.chunk.id, h.chunk.text))
        return {"results": [{"id": h.chunk.id, "title": h.chunk.title, "text": h.chunk.text} for h in hits],
                "note": "Answer only from these results and cite their ids. If nothing fits, say so."}

    def _tool_get_customer(self, session: Session, events: TurnEvents) -> dict[str, Any]:
        profile = self.directory.profile(session.customer_id)
        safe = {k: v for k, v in profile.items() if k not in {"value_score"}}
        return {"profile": safe, "records": self.directory.records(session.customer_id)}

    def _tool_list_open_tickets(self, session: Session, events: TurnEvents) -> dict[str, Any]:
        email = self.directory.profile(session.customer_id)["email"]
        tickets = self.helpdesk.adapter.open_tickets_for(email)
        return {"tickets": [{"id": t.id, "subject": t.subject, "status": t.status.value,
                             "priority": f"P{int(t.priority)}"} for t in tickets]}

    # ---- governed writes ---------------------------------------------------------------
    def _tool_propose_action(self, session: Session, events: TurnEvents, action: str, args: dict[str, Any],
                             description: str) -> dict[str, Any]:
        if action not in self.allowed_actions:
            raise ToolError(f"action '{action}' is not available")
        if not isinstance(args, dict):
            raise ToolError("args must be an object")
        trust_floor, signals = self._burst(session)
        context = self.directory.policy_context(session.customer_id, action, args)
        req = DecisionRequest(tenant_id=session.tenant_id, action=action, args=args, context=context,
                              trust_floor=trust_floor, trust_signals=signals, channel=session.channel,
                              subject=session.customer_id)
        try:
            out = self.gateway.decide(req, by_assistant=True)
        except AssistantRefused:
            session.tried.append(f"{description} -> only the team can do this")
            ticket = self._tool_create_ticket(session, events, subject="A request only the team can handle",
                                              summary=description, requests=[description])
            return {"status": "passed_to_team", "ticket_id": ticket["ticket_id"]}  # so the request isn't lost
        d = out.decision
        message = d.customer_message
        state = out.state.value
        if out.token:
            result = self.gateway.execute(session.tenant_id, d.request_id, token=out.token,
                                          idempotency_key=d.request_id, connector=self.connectors.get(action))
            state = self.gateway.get(session.tenant_id, d.request_id).state.value
            message = d.completion_message if result.ok else OUTCOME_UNKNOWN if result.outcome_unknown else (
                "I couldn't complete that just now, so I've passed it to our team.")
            session.tried.append(f"{description} -> {'done' if result.ok else 'failed: ' + str(result.error)}")
        elif out.repeat:
            if out.state is RequestState.AWAITING_STEP_UP and d.request_id in session.pending:
                # Asked again in the same conversation: the channel sends a new code for the open request.
                message = self.gateway.get(session.tenant_id, d.request_id).decision.customer_message
            else:
                state = "already_open"
            session.tried.append(f"{description} -> earlier request {d.request_id} is still open")
        else:
            if out.state in (RequestState.AWAITING_STEP_UP, RequestState.AWAITING_APPROVAL):
                session.pending[d.request_id] = action
            session.tried.append(f"{description} -> {state}")
        events.decisions.append({"request_id": d.request_id, "action": action, "tier": int(d.tier),
                                 "state": state, "customer_message": message})
        # The model gets the outcome and the customer-safe message, never the token or internal rationale.
        return {"request_id": d.request_id, "status": state, "customer_message": message}

    def _burst(self, session: Session) -> tuple[Tier, list[str]]:
        now = self.clock()
        recent = [t for t in session.action_times if now - t <= self.burst_window_s]
        session.action_times = [*recent, now]
        if len(recent) >= 2 * self.burst_limit:
            return Tier.ESCALATE, ["request_burst_extreme"]
        if len(recent) >= self.burst_limit:
            return Tier.STEP_UP, ["request_burst"]
        return Tier.AUTO, []

    def _tool_create_ticket(self, session: Session, events: TurnEvents, subject: str, summary: str,
                            requests: list[str] | None = None, urgency: float = 0.0, impact: float = 0.0,
                            frustration: float = 0.0, flags: list[str] | None = None,
                            suggested_next_step: str = "") -> dict[str, Any]:
        profile = self.directory.profile(session.customer_id)
        email = str(profile["email"])
        if session.ticket_id:
            note = f"Update from Verita: {summary}"
            self._governed(session, "add_ticket_note",
                           {"ticket_id": session.ticket_id, "body": note, "private": True},
                           {"ticket": {"owned_by_customer": True}})
            ticket = {"ticket_id": session.ticket_id, "updated": True}
            events.ticket = {**(events.ticket or {}), **ticket}
            return ticket
        open_now = self.helpdesk.adapter.open_tickets_for(email)
        pr = prioritize(Signals(urgency=urgency, impact=impact, frustration=frustration,
                                customer_value=float(profile.get("value_score", 0.0)),
                                repeat_contacts=len(open_now), flags=set(flags or [])), self.priority_weights)
        brief = TicketBrief(
            requester_email=email, requester_name=str(profile.get("name", "")), subject=subject[:150],
            summary=summary[:2000], priority=TicketPriority(pr.priority), priority_reasons=pr.reasons,
            tags=["verita", session.channel],
            customer_snapshot={k: str(v) for k, v in profile.items() if k not in {"email", "value_score"}},
            requests=[r[:300] for r in (requests or [])][:10], tried=list(session.tried),
            suggested_next_step=suggested_next_step[:500], pending_request_ids=list(session.pending),
            dedupe_key=session.session_id,
        )
        result = self._governed(session, "create_ticket", {"brief": brief.model_dump(mode="json")}, {})
        if not result["ok"]:
            raise ToolError("could not create the ticket")
        session.ticket_id = str(result["reference"])
        ticket = {"ticket_id": session.ticket_id, "priority": f"P{pr.priority}",
                  "expected_reply": self.sla.get(pr.priority, ""), "reasons": pr.reasons}
        events.ticket = ticket
        return ticket

    def _tool_handoff(self, session: Session, events: TurnEvents, reason: str) -> dict[str, Any]:
        result = self.ensure_ticket(session, events, reason)
        session.handed_off = True
        return result

    def ensure_ticket(self, session: Session, events: TurnEvents, reason: str, *, flags: list[str] | None = None,
                      urgency: float = 0.0) -> dict[str, Any]:
        if session.ticket_id:
            return {"ticket_id": session.ticket_id}
        return self._tool_create_ticket(session, events, subject=reason[:80] or "Customer needs help",
                                        summary=reason, flags=flags, urgency=urgency)

    def _governed(self, session: Session, action: str, args: dict[str, Any],
                  context: dict[str, Any]) -> dict[str, Any]:
        try:
            out = self.gateway.decide(DecisionRequest(tenant_id=session.tenant_id, action=action, args=args,
                                                      context=context, channel=session.channel,
                                                      subject=session.customer_id), by_assistant=True)
        except AssistantRefused:  # no readable policy for it
            return {"ok": False, "reference": None}
        if not out.token:
            return {"ok": False, "reference": None}
        res = self.gateway.execute(session.tenant_id, out.decision.request_id, token=out.token,
                                   idempotency_key=out.decision.request_id, connector=self.helpdesk)
        return {"ok": res.ok, "reference": res.reference}


def tool_result_block(call: ToolCall, result: dict[str, Any], is_error: bool) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(result)}
    if is_error:
        block["is_error"] = True
    return block

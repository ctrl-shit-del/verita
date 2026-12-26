"""Govern any MCP server's tools with the gateway.

`GovernedToolProxy` sits between an agent and a downstream MCP server (a partner's
internal tools, a Connector Bridge, a vendor's server). Every tool call is decided by
policy first:

- tools listed in `read_only` pass straight through (still recorded as evidence);
- tools with a policy run through decide -> token -> idempotent execution;
- tier 1 and 2 calls come back as pending, with a request id, and finish later through
  `resume` once the customer verifies or a human approves;
- anything else is denied by default and escalated.

The downstream only needs an async `call_tool(name, arguments)`, which the MCP Python
SDK's `ClientSession` and `Client` both provide. That keeps this module independent of
SDK version changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from .execution import Gateway
from .models import DecisionRequest, ExecutionResult, RequestState, Tier


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


def _to_result(raw: Any) -> ExecutionResult:
    is_error = bool(getattr(raw, "is_error", False) or getattr(raw, "isError", False))  # SDK versions differ
    structured = getattr(raw, "structured_content", None)
    texts = [getattr(c, "text", "") for c in getattr(raw, "content", []) or [] if getattr(c, "type", "") == "text"]
    detail: dict[str, Any] = {"text": "\n".join(t for t in texts if t)}
    if structured is not None:
        detail["structured"] = structured
    return ExecutionResult(ok=not is_error, detail=detail, error="tool_error" if is_error else None)


class McpToolConnector:
    """Async connector that executes an authorised action as a downstream MCP tool call."""

    def __init__(self, downstream: ToolCaller) -> None:
        self._downstream = downstream

    async def execute(self, action: str, args: dict[str, Any], idempotency_key: str) -> ExecutionResult:
        result = _to_result(await self._downstream.call_tool(action, args))
        # A tool error doesn't say how far the tool got, so it can't count as "nothing happened".
        return result if result.ok else result.model_copy(update={"outcome_unknown": True})


@dataclass
class ProxyResult:
    # executed | failed | blocked | needs_reconciliation | already_open |
    # awaiting_step_up | awaiting_approval | escalated | read
    status: str
    request_id: str | None
    tier: Tier | None
    customer_message: str
    rationale: str
    result: ExecutionResult | None = None
    detail: dict[str, Any] = field(default_factory=dict)


_PENDING = {
    RequestState.AWAITING_STEP_UP: "awaiting_step_up",
    RequestState.AWAITING_APPROVAL: "awaiting_approval",
    RequestState.ESCALATED: "escalated",
}


class GovernedToolProxy:
    def __init__(self, gateway: Gateway, tenant_id: str, downstream: ToolCaller,
                 read_only: set[str] | None = None) -> None:
        self._gw = gateway
        self._tenant = tenant_id
        self._connector = McpToolConnector(downstream)
        self._downstream = downstream
        self._read_only = read_only or set()

    async def call(self, name: str, arguments: dict[str, Any], *, context: dict[str, Any] | None = None,
                   subject: str = "", trust_floor: Tier = Tier.AUTO, trust_signals: list[str] | None = None,
                   channel: str = "mcp") -> ProxyResult:
        if name in self._read_only:
            raw = await self._downstream.call_tool(name, arguments)
            self._gw.record(self._tenant, "read", "-", {"tool": name, "subject": subject, "channel": channel})
            res = _to_result(raw)
            return ProxyResult("read", None, None, "", "Read-only tool.", result=res)

        req = DecisionRequest(tenant_id=self._tenant, action=name, args=arguments, context=context or {},
                              trust_floor=trust_floor, trust_signals=trust_signals or [], channel=channel,
                              subject=subject)
        out = self._gw.decide(req)
        d = out.decision
        if out.state is RequestState.AUTHORIZED and out.token:
            result = await self._gw.execute_async(self._tenant, d.request_id, token=out.token,
                                                  idempotency_key=d.request_id, connector=self._connector)
            return self._finished(d.request_id, d.tier, d.completion_message, d.rationale, result)
        status = "already_open" if out.repeat else _PENDING[out.state]
        return ProxyResult(status, d.request_id, d.tier, d.customer_message, d.rationale)

    async def resume(self, request_id: str, token: str) -> ProxyResult:
        """Finish a call after step-up verification or human approval issued a token."""
        rec = self._gw.get(self._tenant, request_id)
        result = await self._gw.execute_async(self._tenant, request_id, token=token,
                                              idempotency_key=request_id, connector=self._connector)
        d = rec.decision
        return self._finished(request_id, d.tier, d.completion_message, d.rationale, result)

    def _finished(self, request_id: str, tier: Tier, message: str, rationale: str,
                  result: ExecutionResult) -> ProxyResult:
        rec = self._gw.get(self._tenant, request_id)
        status = {RequestState.EXECUTED: "executed", RequestState.BLOCKED: "blocked",
                  RequestState.NEEDS_RECONCILIATION: "needs_reconciliation"}.get(rec.state, "failed")
        return ProxyResult(status, request_id, tier, message, rationale, result=result)

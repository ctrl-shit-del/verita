"""Fake model APIs: turn scripted ModelTurns into each provider's wire format, behind httpx.MockTransport."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from verita_agent import GeminiProvider, ModelTurn, OpenAICompatProvider
from verita_agent.anthropic import AnthropicProvider


def anthropic_body(t: ModelTurn) -> dict[str, Any]:
    return {"content": [*([{"type": "text", "text": t.text}] if t.text else []),
                        *[{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in t.tool_calls]],
            "usage": {"input_tokens": 10, "output_tokens": 5}}


def gemini_body(t: ModelTurn) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [{"text": t.text}] if t.text else []
    for i, c in enumerate(t.tool_calls):
        parts.append({"functionCall": {"id": c.id, "name": c.name, "args": c.input},
                      **({"thoughtSignature": f"sig-{c.id}"} if i == 0 else {})})
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3, "thoughtsTokenCount": 2}}


def openai_body(t: ModelTurn) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": t.text or None}
    if t.tool_calls:
        msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {
            "name": c.name, "arguments": json.dumps(c.input)}} for c in t.tool_calls]
    return {"choices": [{"message": msg}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


BODIES: dict[str, Callable[[ModelTurn], dict[str, Any]]] = {
    "anthropic": anthropic_body, "gemini": gemini_body, "openai_compat": openai_body}


def make(name: str, handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> Any:
    kw = {"client": httpx.Client(transport=httpx.MockTransport(handler)), "sleep": lambda _s: None, **kw}
    if name == "anthropic":
        return AnthropicProvider("k-test", **kw)
    if name == "gemini":
        return GeminiProvider("k-test", **kw)
    return OpenAICompatProvider("k-test", base_url="https://llm.test/v1", model="m", **kw)


def scripted(name: str, turns: list[ModelTurn]) -> Any:
    """Drop-in for ScriptedProvider that goes through the real provider's HTTP code."""
    left = list(turns)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=BODIES[name](left.pop(0) if left else ModelTurn(text="")))

    return make(name, handler)

"""Anthropic Messages API provider (tool use).

    provider = AnthropicProvider(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-sonnet-5-5")

The internal message format already matches the Messages API, so messages pass through.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx

from ._http import ModelHttp
from .provider import Message, ModelTurn, ProviderError, ToolCall, ToolSpec, Usage, as_arguments

__all__ = ["AnthropicProvider", "ProviderError"]

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-sonnet-5-5"


class AnthropicProvider:
    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, *, max_tokens: int = 1024,
                 client: httpx.Client | None = None, timeout: float = 30.0, **http: Any) -> None:
        self._key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self._http = ModelHttp(client, timeout=timeout, **http)

    def build_request(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
            "tools": [{"name": t.name, "description": t.description, "input_schema": t.json_schema()}
                      for t in tools],
        }

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        return self.parse(self._http.post(API_URL, body=self.build_request(system, messages, tools), headers={
            "x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"}))

    @staticmethod
    def parse(body: dict[str, Any]) -> ModelTurn:
        text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
        calls = [ToolCall(id=b["id"], name=b["name"], input=as_arguments(b.get("input")))
                 for b in body.get("content", []) if b.get("type") == "tool_use"]
        u = body.get("usage", {})
        return ModelTurn(text=text, tool_calls=calls,
                         usage=Usage(int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0))))

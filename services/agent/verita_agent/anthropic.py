"""Anthropic Messages API provider (tool use).

    provider = AnthropicProvider(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-sonnet-5-5")

The internal message format already matches the Messages API, so messages pass through.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx

from .provider import Message, ModelTurn, ToolCall, ToolSpec, Usage

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"


class ProviderError(Exception):
    pass


class AnthropicProvider:
    def __init__(self, api_key: str, model: str = "claude-sonnet-5-5", *, max_tokens: int = 1024,
                 client: httpx.Client | None = None, timeout: float = 30.0) -> None:
        self._key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self._client = client or httpx.Client(timeout=timeout)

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
        resp = self._client.post(API_URL, json=self.build_request(system, messages, tools), headers={
            "x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"})
        if resp.status_code != 200:
            raise ProviderError(f"model API returned {resp.status_code}")
        return self.parse(resp.json())

    @staticmethod
    def parse(body: dict[str, Any]) -> ModelTurn:
        text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
        calls = [ToolCall(id=b["id"], name=b["name"], input=b.get("input") or {})
                 for b in body.get("content", []) if b.get("type") == "tool_use"]
        u = body.get("usage", {})
        return ModelTurn(text=text, tool_calls=calls,
                         usage=Usage(int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0))))

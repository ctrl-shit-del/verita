"""Any OpenAI-compatible chat-completions API with tools: Groq, OpenRouter, or a self-hosted server.

    provider = OpenAICompatProvider(key, base_url=GROQ_URL, model="openai/gpt-oss-120b")
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import httpx

from ._http import ModelHttp
from .provider import MALFORMED, Message, ModelTurn, ProviderError, ToolCall, ToolSpec, Usage, as_arguments

GROQ_URL = "https://api.groq.com/openai/v1"
GROQ_MODEL = "openai/gpt-oss-120b"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL = "openrouter/free"  # routes to a free model that supports the request's tools


class OpenAICompatProvider:
    def __init__(self, api_key: str, *, base_url: str, model: str, max_tokens: int = 2048,
                 client: httpx.Client | None = None, timeout: float = 30.0, **http: Any) -> None:
        self._key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._http = ModelHttp(client, timeout=timeout, **http)

    def build_request(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            if isinstance(m["content"], str):
                out.append({"role": m["role"], "content": m["content"]})
                continue
            text = "".join(b["text"] for b in m["content"] if b["type"] == "text")
            uses = [b for b in m["content"] if b["type"] == "tool_use"]
            if text or uses or m["role"] == "assistant":
                msg: dict[str, Any] = {"role": m["role"], "content": text}
                if uses:
                    msg["tool_calls"] = [{"id": b["id"], "type": "function", "function": {
                        "name": b["name"], "arguments": json.dumps(b["input"])}} for b in uses]
                out.append(msg)
            out += [{"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
                    for b in m["content"] if b["type"] == "tool_result"]
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens, "messages": out}
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.json_schema()}} for t in tools]
        return body

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        try:
            body = self._http.post(self._url, body=self.build_request(system, messages, tools), headers={
                "Authorization": f"Bearer {self._key}", "content-type": "application/json"})
        except ProviderError as exc:
            if exc.code == "tool_use_failed":  # Groq: the model wrote an invalid tool call
                return ModelTurn(tool_calls=[_malformed()])
            raise
        return self.parse(body)

    @staticmethod
    def parse(body: dict[str, Any]) -> ModelTurn:
        choices = body.get("choices") or []
        if not choices or choices[0].get("error"):
            raise ProviderError("model API returned no answer")
        msg = choices[0].get("message") or {}
        calls = []
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            calls.append(ToolCall(id=str(c.get("id") or uuid.uuid4().hex), name=str(fn.get("name", "")),
                                  input=_arguments(fn.get("arguments"))))
        u = body.get("usage") or {}
        return ModelTurn(text=str(msg.get("content") or ""), tool_calls=calls,
                         usage=Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)))


def _malformed() -> ToolCall:
    return ToolCall(id=uuid.uuid4().hex, name="malformed_call", input={MALFORMED: True})


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return {MALFORMED: True}
    return as_arguments(raw)

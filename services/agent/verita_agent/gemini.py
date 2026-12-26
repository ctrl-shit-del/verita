"""Google Gemini provider (generateContent with function declarations).

    provider = GeminiProvider(api_key=os.environ["GEMINI_API_KEY"])

Recent Gemini models sign their function calls and refuse the next request if the signature is
missing. Signatures are opaque and provider-specific, so they stay in this class (keyed by call id)
instead of in the shared message format; after a restart the documented placeholder is sent.
"""

from __future__ import annotations

import json
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

import httpx

from ._http import ModelHttp
from .provider import MALFORMED, Message, ModelTurn, ToolCall, ToolSpec, Usage, as_arguments

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3.8-flash"
NO_SIGNATURE = "skip_thought_signature_validator"
_LOCAL_ID = "local_"
_MAX_SIGNATURES = 2000


class GeminiProvider:
    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, *, max_tokens: int = 2048, base_url: str = BASE_URL,
                 client: httpx.Client | None = None, timeout: float = 30.0, **http: Any) -> None:
        self._key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self._base = base_url.rstrip("/")
        self._http = ModelHttp(client, timeout=timeout, **http)
        self._signatures: OrderedDict[str, str] = OrderedDict()

    def build_request(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": self._contents(messages),
            "generationConfig": {"maxOutputTokens": self.max_tokens},
        }
        if tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t.name, "description": t.description,
                 **({"parametersJsonSchema": t.json_schema()} if t.parameters else {})} for t in tools]}]
        return body

    def _contents(self, messages: list[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        names: dict[str, str] = {}
        for m in messages:
            blocks = [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]
            parts: list[dict[str, Any]] = []
            first_call = True
            for b in blocks:
                if b["type"] == "text" and b["text"]:
                    parts.append({"text": b["text"]})
                elif b["type"] == "tool_use":
                    names[b["id"]] = b["name"]
                    part: dict[str, Any] = {"functionCall": {"name": b["name"], "args": b["input"], **_ref(b["id"])}}
                    signature = self._signatures.get(b["id"]) or (NO_SIGNATURE if first_call else None)
                    if signature:  # with parallel calls only the first one is signed
                        part["thoughtSignature"] = signature
                    first_call = False
                    parts.append(part)
                elif b["type"] == "tool_result":
                    parts.append({"functionResponse": {
                        "name": names.get(b["tool_use_id"], "unknown"), "response": _object(b["content"]),
                        **_ref(b["tool_use_id"])}})
            if parts:
                out.append({"role": "model" if m["role"] == "assistant" else "user", "parts": parts})
        return out

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        return self.parse(self._http.post(
            f"{self._base}/models/{self.model}:generateContent", body=self.build_request(system, messages, tools),
            headers={"x-goog-api-key": self._key, "content-type": "application/json"}))

    def parse(self, body: dict[str, Any]) -> ModelTurn:
        candidate = (body.get("candidates") or [{}])[0]
        text, calls = "", []
        for part in (candidate.get("content") or {}).get("parts") or []:
            if part.get("text") and not part.get("thought"):
                text += part["text"]
            if (fc := part.get("functionCall")) is not None:
                call = ToolCall(id=str(fc.get("id") or _LOCAL_ID + uuid.uuid4().hex[:16]), name=str(fc.get("name", "")),
                                input=as_arguments(fc.get("args")))
                if part.get("thoughtSignature"):
                    self._remember(call.id, part["thoughtSignature"])
                calls.append(call)
        if not calls and candidate.get("finishReason") == "MALFORMED_FUNCTION_CALL":
            calls.append(ToolCall(id=_LOCAL_ID + uuid.uuid4().hex[:16], name="malformed_call",
                                  input={MALFORMED: True}))
        u = body.get("usageMetadata") or {}
        return ModelTurn(text=text, tool_calls=calls, usage=Usage(
            int(u.get("promptTokenCount") or 0) + int(u.get("toolUsePromptTokenCount") or 0),
            int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)))

    def _remember(self, call_id: str, signature: str) -> None:
        self._signatures[call_id] = signature
        while len(self._signatures) > _MAX_SIGNATURES:
            self._signatures.popitem(last=False)


def _ref(call_id: str) -> dict[str, str]:
    """Send ids back only when Gemini issued them."""
    return {} if call_id.startswith(_LOCAL_ID) else {"id": call_id}


def _object(content: str) -> dict[str, Any]:
    try:
        value = json.loads(content)
    except ValueError:
        value = content
    return value if isinstance(value, dict) else {"result": value}

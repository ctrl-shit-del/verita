"""Pick the model provider from the environment.

    VERITA_MODEL_PROVIDER   anthropic | gemini | groq | openrouter | simulated (default)
    <NAME>_API_KEY          required by the chosen provider; <NAME>_MODEL overrides its default model
    GROQ_BASE_URL / OPENROUTER_BASE_URL   point at another OpenAI-compatible server
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from .anthropic import DEFAULT_MODEL as ANTHROPIC_MODEL
from .anthropic import AnthropicProvider
from .gemini import DEFAULT_MODEL as GEMINI_MODEL
from .gemini import GeminiProvider
from .openai_compat import GROQ_MODEL, GROQ_URL, OPENROUTER_MODEL, OPENROUTER_URL, OpenAICompatProvider
from .provider import Message, ModelProvider, ModelTurn, ToolCall, ToolSpec

KEY_VARS = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY",
            "openrouter": "OPENROUTER_API_KEY"}


class SimulatedProvider:
    """No model at all: answers with the best help article. Hosts pass their own richer stand-in for demos."""

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        last = messages[-1]["content"]
        if isinstance(last, str):
            return ModelTurn(tool_calls=[ToolCall(id=f"sim{len(messages)}", name="search_knowledge",
                                                  input={"query": last})])
        results = json.loads(last[0]["content"]).get("results") or []
        return ModelTurn(text=results[0]["text"] if results else "I'm not sure. Would you like our team to help?")


def build_provider(name: str, env: Mapping[str, str] | None = None, **kw: Any) -> ModelProvider:
    """A real provider by name. A missing key is an error, not a silent switch to the simulated model."""
    env = os.environ if env is None else env
    if name not in KEY_VARS:
        raise ValueError(f"unknown model provider '{name}'; use one of: {', '.join([*KEY_VARS, 'simulated'])}")
    key = env.get(KEY_VARS[name], "").strip()
    if not key:
        raise ValueError(f"model provider '{name}' needs {KEY_VARS[name]}")
    model = env.get(f"{name.upper()}_MODEL", "").strip()
    if name == "anthropic":
        return AnthropicProvider(key, model or ANTHROPIC_MODEL, **kw)
    if name == "gemini":
        return GeminiProvider(key, model or GEMINI_MODEL, **kw)
    url, default = (GROQ_URL, GROQ_MODEL) if name == "groq" else (OPENROUTER_URL, OPENROUTER_MODEL)
    return OpenAICompatProvider(key, base_url=env.get(f"{name.upper()}_BASE_URL", "").strip() or url,
                                model=model or default, **kw)


def provider_from_env(env: Mapping[str, str] | None = None, *, simulated: ModelProvider | None = None,
                      **kw: Any) -> ModelProvider:
    env = os.environ if env is None else env
    name = env.get("VERITA_MODEL_PROVIDER", "").strip().lower() or "simulated"
    if name == "simulated":
        return simulated or SimulatedProvider()
    return build_provider(name, env, **kw)

"""Model provider interface.

Messages use one internal format (close to the Anthropic Messages API):
    {"role": "user" | "assistant", "content": str | list[block]}
    block: {"type": "text", "text"} | {"type": "tool_use", "id", "name", "input"}
           | {"type": "tool_result", "tool_use_id", "content", "is_error"?}
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol

# Tool-call input used when the model's arguments weren't a JSON object. The toolbox rejects it by name.
MALFORMED = "_malformed_arguments"


def as_arguments(value: Any) -> dict[str, Any]:
    """Tool-call input is always a dict: anything else is marked so the toolbox rejects the call."""
    if value is None:
        return {}
    return value if isinstance(value, dict) else {MALFORMED: True}


class ProviderError(Exception):
    """The model API failed. The message is safe to log: status and error code, never content."""

    def __init__(self, message: str, *, status: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.status, self.code = status, code


class ProviderTimeout(ProviderError):
    """The model API didn't answer in time."""


_deadline: ContextVar[float | None] = ContextVar("verita_model_deadline", default=None)


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """The runtime's remaining time budget; HTTP providers stop retrying and waiting when it runs out."""
    token = _deadline.set(time.monotonic() + max(0.0, seconds))
    try:
        yield
    finally:
        _deadline.reset(token)


def time_left() -> float | None:
    end = _deadline.get()
    return None if end is None else max(0.0, end - time.monotonic())


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema object
    required: tuple[str, ...] = ()

    def json_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.parameters, "required": list(self.required),
                "additionalProperties": False}


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


@dataclass
class ModelTurn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


Message = dict[str, Any]


class ModelProvider(Protocol):
    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn: ...


class ScriptedProvider:
    """Plays back fixed turns. For tests and evals: makes the runtime deterministic."""

    def __init__(self, turns: list[ModelTurn]) -> None:
        self._turns = list(turns)
        self.seen: list[list[Message]] = []

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        self.seen.append([dict(m) for m in messages])
        return self._turns.pop(0) if self._turns else ModelTurn(text="")


class FunctionProvider:
    """Wraps a function (system, messages, tools) -> ModelTurn. For demos and simulations."""

    def __init__(self, fn: Callable[[str, list[Message], Sequence[ToolSpec]], ModelTurn]) -> None:
        self._fn = fn

    def complete(self, system: str, messages: list[Message], tools: Sequence[ToolSpec]) -> ModelTurn:
        return self._fn(system, messages, tools)

"""Every model provider: wire format, retries, malformed output, and the runtime suite over a fake transport."""

from __future__ import annotations

import inspect
import json
from typing import Any

import httpx
import pytest
import test_runtime
from provider_wires import BODIES, make, scripted

from sandbox import TENANT, build_world
from verita_agent import Copilot, ModelTurn, ProviderError, Session, SimulatedProvider, ToolCall, provider_from_env
from verita_agent.gemini import NO_SIGNATURE, GeminiProvider
from verita_agent.openai_compat import OpenAICompatProvider
from verita_agent.provider import time_limit
from verita_agent.toolbox import TOOLS

ALL = sorted(BODIES)
HI = [{"role": "user", "content": "hi"}]


def replies(*items: Any) -> tuple[Any, list[httpx.Request]]:
    """A handler that plays back responses/exceptions in order and records the requests."""
    queue, seen = list(items), []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item  # type: ignore[no-any-return]

    return handler, seen


def ok(name: str, turn: ModelTurn) -> httpx.Response:
    return httpx.Response(200, json=BODIES[name](turn))


# ---- shared behaviour --------------------------------------------------------------------
@pytest.mark.parametrize("name", ALL)
def test_text_reply_and_usage(name: str) -> None:
    handler, seen = replies(ok(name, ModelTurn(text="Hello there")))
    turn = make(name, handler).complete("sys", HI, TOOLS)
    assert turn.text == "Hello there" and turn.tool_calls == []
    assert (turn.usage.input_tokens, turn.usage.output_tokens) == (10, 5)
    assert "k-test" not in str(seen[0].url)  # keys travel in headers, never in URLs that get logged


@pytest.mark.parametrize("name", ALL)
def test_single_and_multiple_tool_calls(name: str) -> None:
    calls = [ToolCall("a", "get_customer", {}), ToolCall("b", "search_knowledge", {"query": "x"})]
    for n in (1, 2):
        handler, _ = replies(ok(name, ModelTurn(tool_calls=calls[:n])))
        assert make(name, handler).complete("sys", HI, TOOLS).tool_calls == calls[:n]


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("status", [429, 500, 503])
def test_retries_then_succeeds(name: str, status: int) -> None:
    waits: list[float] = []
    handler, seen = replies(httpx.Response(status, headers={"retry-after": "2"}), ok(name, ModelTurn(text="ok")))
    assert make(name, handler, sleep=waits.append).complete("sys", HI, TOOLS).text == "ok"
    assert len(seen) == 2 and waits == [2.0]


@pytest.mark.parametrize("name", ALL)
def test_client_errors_are_not_retried_and_leak_nothing(name: str) -> None:
    handler, seen = replies(httpx.Response(401, json={"error": {"message": "bad key k-test", "type": "auth"}}))
    with pytest.raises(ProviderError) as e:
        make(name, handler).complete("sys", HI, TOOLS)
    assert len(seen) == 1 and e.value.status == 401 and "k-test" not in str(e.value)


@pytest.mark.parametrize("name", ALL)
def test_timeout_becomes_a_handoff_not_a_crash(name: str) -> None:
    handler, seen = replies(*[httpx.ReadTimeout("slow")] * 3)
    w = build_world(make(name, handler))
    r = w.runtime.handle(Session(tenant_id=TENANT, customer_id="cust_asha"), "hello")
    assert len(seen) == 3 and r.handed_off and r.ticket and r.provider_error == "model API unreachable: ReadTimeout"
    assert "passing it to our team" in r.text


@pytest.mark.parametrize("name", ALL)
def test_retry_wait_never_exceeds_the_runtime_budget(name: str) -> None:
    waits: list[float] = []
    handler, seen = replies(httpx.Response(429, headers={"retry-after": "25"}))
    with time_limit(5), pytest.raises(ProviderError, match="429"):
        make(name, handler, sleep=waits.append).complete("sys", HI, TOOLS)
    assert len(seen) == 1 and waits == []
    assert seen[0].extensions["timeout"]["read"] <= 5
    with time_limit(0), pytest.raises(ProviderError, match="no time left"):
        make(name, handler).complete("sys", HI, TOOLS)


@pytest.mark.parametrize("name", ALL)
def test_wrong_typed_arguments_are_rejected_calls(name: str) -> None:
    bad = [ToolCall("a", "search_knowledge", {"query": 7}),
           ToolCall("b", "create_ticket", {"subject": "s", "summary": "s", "urgency": "very"}),
           ToolCall("c", "create_ticket", {"subject": "s", "summary": "s", "requests": [1]})]
    w = build_world(scripted(name, [ModelTurn(tool_calls=bad), ModelTurn(text="ok")]))
    r = w.runtime.handle(Session(tenant_id=TENANT, customer_id="cust_asha"), "x")
    assert len(r.rejected_calls) == 3 and all("wrong type" in x for x in r.rejected_calls) and r.ticket is None


def test_copilot_falls_back_to_the_template_when_the_model_is_down() -> None:
    w = build_world(SimulatedProvider())
    handler, _ = replies(httpx.Response(401))
    cp = Copilot(tenant_id=TENANT, directory=w.directory, helpdesk=w.helpdesk, retriever=w.toolbox.knowledge,
                 gateway=w.gateway, sources=[], provider=make("gemini", handler))
    assert cp.draft("cust_asha", "how long do refunds take?").generated_by == "template"


# ---- malformed arguments, per wire format -------------------------------------------------------
def _openai_args(raw: Any) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
        {"id": "a", "function": {"name": "search_knowledge", "arguments": raw}}]}}]})


@pytest.mark.parametrize(("name", "response"), [
    ("openai_compat", _openai_args('{"query": "ref')),
    ("openai_compat", _openai_args("[1, 2]")),
    ("openai_compat", httpx.Response(400, json={"error": {"code": "tool_use_failed", "failed_generation": "<x>",
                                                          "type": "invalid_request_error"}})),
    ("gemini", httpx.Response(200, json={"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL"}]})),
    ("gemini", httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "search_knowledge", "args": "oops"}}]}}]})),
    ("anthropic", httpx.Response(200, json={"content": [{"type": "tool_use", "id": "a", "name": "search_knowledge",
                                                         "input": ["oops"]}]})),
])
def test_malformed_arguments_become_a_rejected_call(name: str, response: httpx.Response) -> None:
    handler, seen = replies(response, ok(name, ModelTurn(text="Sorry")))
    w = build_world(make(name, handler))
    r = w.runtime.handle(Session(tenant_id=TENANT, customer_id="cust_asha"), "x")
    assert len(r.rejected_calls) == 1 and "JSON object" in r.rejected_calls[0]
    assert len(seen) == 2 and r.provider_error is None  # the model was told and got another go


def test_missing_arguments_mean_no_arguments() -> None:
    for raw in ("", None, "null"):
        handler, _ = replies(_openai_args(raw))
        assert make("openai_compat", handler).complete("s", HI, TOOLS).tool_calls[0].input == {}


# ---- request formats --------------------------------------------------------------------------
HISTORY = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": [{"type": "text", "text": "Checking."},
                                      {"type": "tool_use", "id": "a", "name": "get_customer", "input": {}},
                                      {"type": "tool_use", "id": "b", "name": "search_knowledge",
                                       "input": {"query": "x"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": '{"plan": 1}'},
                                 {"type": "tool_result", "tool_use_id": "b", "content": '{"error": "no"}',
                                  "is_error": True}]},
]


def test_openai_request_format() -> None:
    body = make("openai_compat", replies()[0]).build_request("sys", HISTORY, TOOLS)
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool", "tool"]
    assert json.loads(body["messages"][2]["tool_calls"][1]["function"]["arguments"]) == {"query": "x"}
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "a", "content": '{"plan": 1}'}
    assert body["tools"][0]["function"]["parameters"]["required"] == ["query"]


def test_gemini_request_format_and_signatures() -> None:
    handler, seen = replies(ok("gemini", ModelTurn(tool_calls=[ToolCall("a", "get_customer", {}),
                                                               ToolCall("b", "search_knowledge", {"query": "x"})])),
                            ok("gemini", ModelTurn(text="ok")))
    p = make("gemini", handler)
    p.complete("sys", HI, TOOLS)
    p.complete("sys", HISTORY, TOOLS)
    assert seen[0].headers["x-goog-api-key"] == "k-test"
    body = json.loads(seen[1].content)
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    _, first, second = body["contents"][1]["parts"]
    assert first["thoughtSignature"] == "sig-a" and "thoughtSignature" not in second
    assert body["contents"][2]["parts"][1]["functionResponse"] == {"id": "b", "name": "search_knowledge",
                                                                   "response": {"error": "no"}}
    decls = {d["name"]: d for d in body["tools"][0]["functionDeclarations"]}
    assert "parametersJsonSchema" not in decls["get_customer"]
    assert decls["search_knowledge"]["parametersJsonSchema"]["required"] == ["query"]
    restarted = make("gemini", handler).build_request("sys", HISTORY, TOOLS)  # signatures lost with the process
    assert restarted["contents"][1]["parts"][1]["thoughtSignature"] == NO_SIGNATURE


def test_error_inside_a_200_is_retried_like_its_status() -> None:
    handler, seen = replies(httpx.Response(200, json={"error": {"code": 429, "message": "x"}}),
                            ok("openai_compat", ModelTurn(text="ok")))
    assert make("openai_compat", handler).complete("s", HI, TOOLS).text == "ok" and len(seen) == 2


# ---- provider_from_env --------------------------------------------------------------------
def test_provider_from_env() -> None:
    assert isinstance(provider_from_env({}), SimulatedProvider)
    assert isinstance(provider_from_env({"GEMINI_API_KEY": "k"}), SimulatedProvider)  # a key alone switches nothing
    mine = SimulatedProvider()
    assert provider_from_env({}, simulated=mine) is mine
    g = provider_from_env({"VERITA_MODEL_PROVIDER": "Gemini", "GEMINI_API_KEY": "k", "GEMINI_MODEL": "gm"})
    assert isinstance(g, GeminiProvider) and g.model == "gm"
    q = provider_from_env({"VERITA_MODEL_PROVIDER": "groq", "GROQ_API_KEY": "k"})
    o = provider_from_env({"VERITA_MODEL_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "k",
                           "OPENROUTER_BASE_URL": "http://local/v1/"})
    assert isinstance(q, OpenAICompatProvider) and q._url == "https://api.groq.com/openai/v1/chat/completions"
    assert isinstance(o, OpenAICompatProvider) and o._url == "http://local/v1/chat/completions"
    with pytest.raises(ValueError, match="needs GEMINI_API_KEY"):
        provider_from_env({"VERITA_MODEL_PROVIDER": "gemini"})
    with pytest.raises(ValueError, match="unknown model provider"):
        provider_from_env({"VERITA_MODEL_PROVIDER": "gemni"})


def test_simulated_provider_answers_from_articles() -> None:
    w = build_world(SimulatedProvider())
    r = w.runtime.handle(Session(tenant_id=TENANT, customer_id="cust_asha"), "Can I change my EMI date?")
    assert "once per loan year" in r.text and r.citations


# ---- the runtime's own suite, through each provider ------------------------------------------------
def _runtime_cases() -> list[Any]:
    cases = []
    for name, fn in inspect.getmembers(test_runtime, inspect.isfunction):
        if not name.startswith("test_") or "ScriptedProvider" not in inspect.getsource(fn):
            continue
        marks = [m for m in getattr(fn, "pytestmark", []) if m.name == "parametrize"]
        argsets = marks[0].args[1] if marks else [()]
        cases += [pytest.param(fn, args, id=f"{name}{i if marks else ''}") for i, args in enumerate(argsets)]
    return cases


RUNTIME_CASES = _runtime_cases()


def test_runtime_suite_was_found() -> None:
    assert len(RUNTIME_CASES) >= 17


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize(("fn", "args"), RUNTIME_CASES)
def test_runtime_suite_through_provider(name: str, fn: Any, args: tuple[Any, ...],
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(test_runtime, "ScriptedProvider", lambda turns: scripted(name, turns))
    fn(*args)

"""OpenAI-compatible client against a mocked HTTP transport (no network)."""
import json

import httpx
import pytest
from pydantic import BaseModel

from nightwatch.llm import LLMError, Message, ToolCall, ToolDef
from nightwatch.llm.openai_compat import OpenAICompatLLM


def make(handler):
    return OpenAICompatLLM("http://x/v1", "k", "m", max_retries=1,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def reply(msg, status=200):
    return httpx.Response(status, json={"choices": [{"message": msg, "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 7, "completion_tokens": 3}})


class Plan(BaseModel):
    mode: str


async def test_tool_call_roundtrip_and_request_shape():
    seen = {}

    def h(req):
        seen.update(json.loads(req.content))
        return reply({"content": None, "tool_calls": [{"id": "c1", "type": "function",
                      "function": {"name": "logs_query", "arguments": '{"service": "a"}'}}]})
    llm = make(h)
    r = await llm.complete(system="sys", tools=[ToolDef("logs_query", "d", {"type": "object"})],
                           tool_choice="any",
                           messages=[Message("user", "go"),
                                     Message("assistant", "", [ToolCall("p", "logs_query", {})]),
                                     Message("tool", "res", tool_call_id="p")])
    assert r.tool_calls[0].args == {"service": "a"} and r.usage.input_tokens == 7
    assert seen["tool_choice"] == "required" and seen["messages"][0]["role"] == "system"
    assert [m["role"] for m in seen["messages"]] == ["system", "user", "assistant", "tool"]


async def test_malformed_tool_args_become_empty_dict_not_crash():
    llm = make(lambda req: reply({"content": "", "tool_calls": [{"id": "c", "type": "function",
               "function": {"name": "t", "arguments": "{not json"}}]}))
    r = await llm.complete(system="s", messages=[Message("user", "x")])
    assert r.tool_calls[0].args == {}


async def test_structured_forces_named_tool():
    llm = make(lambda req: reply({"content": None, "tool_calls": [{"id": "c", "type": "function",
               "function": {"name": "submit", "arguments": '{"mode": "single"}'}}]}))
    assert (await llm.structured(system="s", messages=[Message("user", "x")], schema=Plan)).mode == "single"


async def test_rate_limit_retries_then_raises():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "slow"}})
    with pytest.raises(LLMError) as ei:
        await make(h).complete(system="s", messages=[Message("user", "x")])
    assert ei.value.retryable and len(calls) == 2


def make_gemini(handler):
    return OpenAICompatLLM("https://generativelanguage.googleapis.com/v1beta/openai/", "k", "m", max_retries=1,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _history(calls):
    return [Message("user", "go"), Message("assistant", "", calls), Message("tool", "res", tool_call_id="c1")]


async def test_gemini_thought_signature_is_echoed_back_on_the_next_turn():
    """Gemini requires the signature it returned with a tool call to come back with that call."""
    sent = []

    def h(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            return reply({"content": None, "tool_calls": [{"id": "c1", "type": "function",
                          "function": {"name": "t", "arguments": "{}"},
                          "extra_content": {"google": {"thought_signature": "SIG123"}}}]})
        return reply({"content": "done"})
    llm = make_gemini(h)
    r1 = await llm.complete(system="s", messages=[Message("user", "go")])
    assert r1.tool_calls[0].extra == {"google": {"thought_signature": "SIG123"}}
    await llm.complete(system="s", messages=_history(r1.tool_calls))
    assert sent[1]["messages"][2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "SIG123"


async def test_history_from_another_provider_gets_the_documented_bypass_signature_for_gemini_only():
    sent = []

    def h(req):
        sent.append(json.loads(req.content))
        return reply({"content": "ok"})
    foreign = [ToolCall("c1", "t", {}, extra={"google": {"thought_signature": "SIG"}}), ToolCall("c2", "t", {})]
    await make_gemini(h).complete(system="s", messages=_history([ToolCall("c1", "t", {})]))
    assert sent[0]["messages"][2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    await make(h).complete(system="s", messages=_history(foreign))          # any other provider never sees the field
    assert all("extra_content" not in c for c in sent[1]["messages"][2]["tool_calls"])


async def test_daily_quota_is_not_retried_and_reports_the_wait():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(429, json={"error": {"message": "Quota exceeded. Please retry in 6h5m9.19s."}})
    with pytest.raises(LLMError) as ei:
        await make(h).complete(system="s", messages=[Message("user", "x")])
    assert len(calls) == 1 and ei.value.retry_after and ei.value.retry_after > 21000     # no sleep-and-retry loop

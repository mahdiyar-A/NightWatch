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

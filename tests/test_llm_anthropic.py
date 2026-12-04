"""Anthropic client against a mocked transport: request shape, tool round-trip, retry behaviour."""
import json

import httpx2 as httpx   # the Anthropic SDK is built on httpx2
import pytest

from nightwatch.llm import LLMError, Message, ToolCall, ToolDef
from nightwatch.llm.anthropic_llm import AnthropicLLM


def make(handler, retries=1):
    return AnthropicLLM(api_key="k", default_model="m", max_retries=retries,
                        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def ok(content):
    return httpx.Response(200, json={"id": "m1", "type": "message", "role": "assistant", "model": "m",
                                     "content": content, "stop_reason": "tool_use",
                                     "usage": {"input_tokens": 11, "output_tokens": 4}})


async def test_tool_roundtrip_merges_parallel_results_into_one_user_turn():
    seen = {}

    def h(req):
        seen.update(json.loads(req.content))
        return ok([{"type": "tool_use", "id": "tu_9", "name": "logs_query", "input": {"service": "a"}}])
    llm = make(h)
    r = await llm.complete(system="s", tool_choice="any", tools=[ToolDef("logs_query", "d", {"type": "object"})],
                           messages=[Message("user", "go"),
                                     Message("assistant", "", [ToolCall("a", "x", {}), ToolCall("b", "y", {})]),
                                     Message("tool", "r1", tool_call_id="a"),
                                     Message("tool", "r2", tool_call_id="b", is_error=True)])
    assert r.tool_calls[0].id == "tu_9" and llm.usage.input_tokens == 11
    roles = [m["role"] for m in seen["messages"]]
    assert roles == ["user", "assistant", "user"]                       # both results in ONE user turn
    assert [b["tool_use_id"] for b in seen["messages"][2]["content"]] == ["a", "b"]
    assert seen["tool_choice"] == {"type": "any"} and seen["system"] == "s"


async def test_retries_rate_limit_then_succeeds_and_gives_up_cleanly():
    n = {"c": 0}

    def flaky(req):
        n["c"] += 1
        if n["c"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}})
        return ok([{"type": "text", "text": "hi"}])
    assert (await make(flaky).complete(system="s", messages=[Message("user", "x")])).text == "hi"

    def dead(req):
        return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})
    with pytest.raises(LLMError) as ei:
        await make(dead, retries=1).complete(system="s", messages=[Message("user", "x")])
    assert ei.value.retryable


async def test_non_retryable_error_fails_fast():
    calls = []

    def bad(req):
        calls.append(1)
        return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "nope"}})
    with pytest.raises(LLMError) as ei:
        await make(bad, retries=3).complete(system="s", messages=[Message("user", "x")])
    assert not ei.value.retryable and len(calls) == 1

"""Anthropic implementation of the LLM interface (tool calling + structured output)."""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import anthropic
from pydantic import BaseModel

from .base import LLMError, LLMResponse, Message, ToolCall, ToolDef, Usage

log = logging.getLogger("nightwatch.llm")


def _to_api_messages(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.content or "(empty)"})
        elif m.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            for tc in m.tool_calls:
                blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.args})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(empty)"}]})
        else:  # tool result -> user turn; consecutive results merge into one turn
            block = {"type": "tool_result", "tool_use_id": m.tool_call_id,
                     "content": m.content or "(empty)", "is_error": m.is_error}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
    return out


class AnthropicLLM:
    def __init__(self, api_key: str | None = None, default_model: str = "claude-sonnet-5-5",
                 max_retries: int = 4, http_client=None):
        self.client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0, http_client=http_client)
        self.default_model = default_model
        self.max_retries = max_retries
        self.usage = Usage()

    async def _call(self, **kw: Any) -> Any:
        """Retry rate limits / overloads with exponential backoff + jitter, honoring Retry-After."""
        for attempt in range(self.max_retries + 1):
            try:
                return await self.client.messages.create(**kw)
            except anthropic.RateLimitError as e:
                delay = _retry_after(e) or min(30.0, 2.0 ** attempt)
                err = LLMError(f"rate limited: {e}", retryable=True, retry_after=delay)
            except (anthropic.APIConnectionError, anthropic.InternalServerError) as e:
                delay = min(30.0, 2.0 ** attempt)
                err = LLMError(f"transient api error: {e}", retryable=True)
            except anthropic.APIStatusError as e:
                if e.status_code == 529:
                    delay = min(30.0, 2.0 ** attempt)
                    err = LLMError(f"overloaded: {e}", retryable=True)
                else:
                    raise LLMError(f"api error {e.status_code}: {e}") from e
            if attempt >= self.max_retries:
                raise err
            await asyncio.sleep(delay + random.uniform(0, 0.5))
        raise LLMError("unreachable")

    async def complete(self, *, system, messages, tools=None, model=None, max_tokens=4096,
                       tool_choice="auto", purpose="") -> LLMResponse:
        kw: dict[str, Any] = dict(model=_real_model(model) or self.default_model, max_tokens=max_tokens,
                                  system=system, messages=_to_api_messages(messages))
        if tools:
            kw["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
                           for t in tools]
            forced = tool_choice not in ("auto", "", "none")
            if tool_choice == "none":
                kw["tool_choice"] = {"type": "none"}
            elif forced and not getattr(self, "_no_forced_choice", False):
                kw["tool_choice"] = {"type": "any"} if tool_choice == "any" else {"type": "tool", "name": tool_choice}
            elif forced:
                kw["system"] = system + _force_hint(tool_choice)
        try:
            resp = await self._call(**kw)
        except LLMError as e:
            # Some current models accept only tool_choice auto/none: remember it, ask in words instead, and retry.
            forced_kind = (kw.get("tool_choice") or {}).get("type")
            if "tool_choice" not in str(e) or "not supported" not in str(e) or forced_kind not in ("any", "tool"):
                raise
            self._no_forced_choice = True
            kw.pop("tool_choice")
            kw["system"] = system + _force_hint(tool_choice)
            resp = await self._call(**kw)
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        usage = Usage(resp.usage.input_tokens, resp.usage.output_tokens)
        self.usage.add(usage)
        return LLMResponse(text=text, tool_calls=calls, usage=usage, stop_reason=resp.stop_reason or "")

    async def structured(self, *, system, messages, schema: type[BaseModel], model=None,
                         max_tokens=4096, purpose=""):
        tool = ToolDef("submit", f"Submit the {schema.__name__} result.", schema.model_json_schema())
        r = await self.complete(system=system, messages=messages, tools=[tool], model=model,
                                max_tokens=max_tokens, tool_choice="submit", purpose=purpose)
        if not r.tool_calls:
            raise LLMError("model did not return structured output")
        return schema.model_validate(r.tool_calls[0].args)


def _force_hint(tool_choice: str) -> str:
    if tool_choice == "any":
        return "\n\nYou must respond by calling one of the provided tools. Do not answer in plain text."
    return f"\n\nYou must respond by calling the `{tool_choice}` tool. Do not answer in plain text."


def _retry_after(e: anthropic.RateLimitError) -> float | None:
    try:
        v = e.response.headers.get("retry-after")
        return float(v) if v else None
    except Exception:
        return None


def make_llm(provider: str, **kw: Any):
    from .fake import FakeLLM
    if provider == "anthropic":
        return AnthropicLLM(**kw)
    return FakeLLM(**kw)


def _real_model(model: str | None) -> str | None:
    """`tier:*` aliases are router hints; a single-model client has no tiers, so it uses its default."""
    return None if (model or "").startswith("tier:") else model

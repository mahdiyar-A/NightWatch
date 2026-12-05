"""LLM implementation for any OpenAI-compatible endpoint, so NightWatch runs on free and
open-weight models: Ollama (local), Groq / OpenRouter free tiers, Gemini's compat endpoint,
vLLM, llama.cpp server. Uses the official `openai` SDK; only base_url/key/model change.

Open models are less reliable at tool calling than frontier ones. That is by design handled
upstream: findings are validated and corrected, loops are guarded, failures become stubs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any

import openai
from pydantic import BaseModel

from .base import LLMError, LLMResponse, Message, ToolCall, ToolDef, Usage

log = logging.getLogger("nightwatch.llm")


GEMINI_SKIP_SIGNATURE = {'google': {'thought_signature': 'skip_thought_signature_validator'}}


def _to_api_messages(system: str, messages: list[Message], gemini: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.content or "(empty)"})
        elif m.role == "assistant":
            msg: dict[str, Any] = {"role": "assistant", "content": m.content or None}
            if m.tool_calls:
                msg["tool_calls"] = [{"id": t.id, "type": "function",
                                      "function": {"name": t.name, "arguments": json.dumps(t.args)},
                                      **_extra_for(t, gemini)}
                                     for t in m.tool_calls]
            out.append(msg)
        else:
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content or "(empty)"})
    return out


def _parse_args(raw: str | None) -> dict[str, Any]:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}   # malformed tool args from a weak model: the tool returns an error the model can fix


class OpenAICompatLLM:
    def __init__(self, base_url: str, api_key: str = "not-needed", default_model: str = "llama-3.3-70b-versatile",
                 max_retries: int = 4, http_client: Any = None):
        self.client = openai.AsyncOpenAI(base_url=base_url, api_key=api_key or "not-needed",
                                         max_retries=0, http_client=http_client)
        self.default_model = default_model
        self.gemini = 'generativelanguage.googleapis.com' in base_url
        self.max_retries = max_retries
        self.usage = Usage()

    async def _call(self, **kw: Any) -> Any:
        for attempt in range(self.max_retries + 1):
            try:
                return await self.client.chat.completions.create(**kw)
            except openai.RateLimitError as e:
                delay = _retry_after(e) or min(30.0, 2.0 ** attempt)
                if delay > 60:
                    # A daily/hourly quota ("retry in 6h"), not a burst limit: sleeping or retrying is pointless.
                    # Hand it to the router, which benches this model until the quota returns.
                    raise LLMError(f"quota exhausted, retry in {int(delay)}s: {e}", retryable=True, retry_after=delay) from e
                err = LLMError(f"rate limited: {e}", retryable=True, retry_after=delay)
            except (openai.APIConnectionError, openai.InternalServerError, openai.APITimeoutError) as e:
                delay = min(30.0, 2.0 ** attempt)
                err = LLMError(f"transient api error: {e}", retryable=True)
            except openai.APIStatusError as e:
                try:
                    body = (e.response.text or "")[:400].replace("\n", " ")   # providers put the real reason in the body
                except Exception:  # noqa: BLE001
                    body = ""
                raise LLMError(f"api error {e.status_code}: {e} {body}".strip()) from e
            if attempt >= self.max_retries:
                raise err
            await asyncio.sleep(delay + random.uniform(0, 0.5))
        raise LLMError("unreachable")

    async def complete(self, *, system, messages, tools=None, model=None, max_tokens=4096,
                       tool_choice="auto", purpose="") -> LLMResponse:
        kw: dict[str, Any] = dict(model=_real_model(model) or self.default_model, max_tokens=max_tokens, temperature=0,
                                  messages=_to_api_messages(system, messages, self.gemini))
        if tools:
            kw["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                              "parameters": t.input_schema}} for t in tools]
            if tool_choice == "any":
                kw["tool_choice"] = "required"
            elif tool_choice == "none":
                kw["tool_choice"] = "none"
            elif tool_choice not in ("auto", ""):
                kw["tool_choice"] = {"type": "function", "function": {"name": tool_choice}}
        resp = await self._call(**kw)
        if not resp.choices:
            raise LLMError("empty response from model")
        msg = resp.choices[0].message
        calls = [ToolCall(tc.id, tc.function.name, _parse_args(tc.function.arguments), _extra_content(tc))
                 for tc in (msg.tool_calls or [])]
        u = resp.usage
        usage = Usage(getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0)
        self.usage.add(usage)
        return LLMResponse(text=msg.content or "", tool_calls=calls, usage=usage,
                           stop_reason=resp.choices[0].finish_reason or "")

    async def structured(self, *, system, messages, schema: type[BaseModel], model=None,
                         max_tokens=4096, purpose=""):
        tool = ToolDef("submit", f"Submit the {schema.__name__} result.", schema.model_json_schema())
        r = await self.complete(system=system, messages=messages, tools=[tool], model=model,
                                max_tokens=max_tokens, tool_choice="submit", purpose=purpose)
        if not r.tool_calls:
            raise LLMError("model did not return structured output")
        return schema.model_validate(r.tool_calls[0].args)


_RETRY_IN = re.compile(r"retry in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s", re.IGNORECASE)


def _retry_after(e: openai.RateLimitError) -> float | None:
    try:
        v = e.response.headers.get("retry-after")
        if v:
            return float(v)
        m = _RETRY_IN.search(e.response.text or "")      # e.g. Gemini: "Please retry in 6h5m9.19s"
        if m:
            return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3))
    except Exception:  # noqa: BLE001
        pass
    return None


def _real_model(model: str | None) -> str | None:
    """`tier:*` aliases are router hints; a single-model client has no tiers, so it uses its default."""
    return None if (model or "").startswith("tier:") else model


def _extra_content(tc: Any) -> dict[str, Any] | None:
    """Vendor extensions on a tool call (Gemini's `extra_content.google.thought_signature`) arrive as extra fields on
    the SDK object. Keep them so the next request can echo them back; a missing signature is rejected with a 400."""
    try:
        extra = getattr(tc, "model_extra", None) or {}
        v = extra.get("extra_content")
        return dict(v) if isinstance(v, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _extra_for(t: ToolCall, gemini: bool) -> dict[str, Any]:
    """Echo vendor data only to the vendor that produced it. Gemini rejects a replayed tool call without a thought
    signature; when the history came from another model (escalation across providers) its documented bypass value is
    used. Other providers must never see the field."""
    if not gemini:
        return {}
    return {"extra_content": t.extra or GEMINI_SKIP_SIGNATURE}

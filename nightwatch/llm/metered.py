"""Token accounting wrapper: counts what every model call in one run consumed."""
from __future__ import annotations

from ..telemetry import tracer
from .base import LLM, LLMResponse, Usage


class MeteredLLM:
    def __init__(self, inner: LLM):
        self.inner = inner
        self.usage = Usage()

    async def complete(self, **kw) -> LLMResponse:
        with tracer().start_as_current_span("llm.call") as span:
            span.set_attribute("nightwatch.purpose", kw.get("purpose") or "")
            r = await self.inner.complete(**kw)
            span.set_attribute("gen_ai.usage.input_tokens", r.usage.input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", r.usage.output_tokens)
            span.set_attribute("nightwatch.tool_calls", len(r.tool_calls))
        self.usage.add(r.usage)
        return r

    async def structured(self, **kw):
        # structured() returns only the model object, so read the inner client's running total when it has one.
        before = _snapshot(self.inner)
        out = await self.inner.structured(**kw)
        after = _snapshot(self.inner)
        self.usage.add(Usage(max(0, after.input_tokens - before.input_tokens),
                             max(0, after.output_tokens - before.output_tokens)))
        return out


def _snapshot(llm) -> Usage:
    u = getattr(llm, "usage", None)
    return Usage(getattr(u, "input_tokens", 0), getattr(u, "output_tokens", 0)) if u is not None else Usage()

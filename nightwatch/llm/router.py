"""Capability-aware model routing.

Different jobs need different models. A 3B local model is fine for summarising a log dump and
useless for weighing five conflicting findings; a frontier-class model is wasted on both.
The router makes that explicit and enforces it in code:

* every model profile declares the highest tier it is trusted with (light < standard < heavy);
* every call carries a purpose, and a purpose has a minimum tier (data below, overridable per
  role with `model: tier:light` in a role file);
* the cheapest *sufficient* healthy model is chosen, never a weaker one;
* if that model fails, or returns something unusable for a forced tool call or schema, the call
  escalates to the next more capable model instead of failing the investigation;
* a startup probe checks tool calling for real, and a model that cannot do it is capped to
  tool-free jobs;
* a circuit breaker stops sending traffic to a model that keeps failing.

Strict purposes (triage, investigation, synthesis) never degrade to a weaker model: with no capable
model available they raise `LLMError`, and the callers' existing fallbacks (stub finding, partial
report) take over. Relaxed purposes (summarising, the safety judge) may use any model.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from .. import metrics
from .base import LLM, LLMError, LLMResponse, Message, ToolDef, Usage

log = logging.getLogger("nightwatch.llm.router")


class Tier(IntEnum):
    LIGHT = 0       # summaries, classification, the safety judge
    STANDARD = 1    # tool-using investigation, triage plans
    HEAVY = 2       # cross-evidence synthesis, escalations

    @classmethod
    def parse(cls, v: str | int | "Tier") -> "Tier":
        if isinstance(v, Tier):
            return v
        if isinstance(v, int):
            return cls(v)
        return cls[str(v).strip().upper()]


# purpose -> (minimum tier, strict). Strict purposes never run on a weaker model.
PURPOSE_POLICY: dict[str, tuple[Tier, bool]] = {
    "summarize": (Tier.LIGHT, False),
    "judge": (Tier.LIGHT, False),
    "recurrence": (Tier.STANDARD, True),
    "triage": (Tier.STANDARD, True),
    "investigator": (Tier.STANDARD, True),
    "synthesis": (Tier.HEAVY, True),
}
DEFAULT_POLICY = (Tier.STANDARD, True)


@dataclass
class Profile:
    name: str
    llm: LLM
    model_id: str
    tier: Tier                      # highest tier this model is trusted with (declared, then probe-capped)
    cost: float = 1.0               # relative price, breaks ties among equally capable models
    supports_tools: bool = True
    # runtime health
    failures: int = 0
    unhealthy_until: float = 0.0
    calls: int = 0
    escalated_from: int = 0
    usage: Usage = field(default_factory=Usage)
    # Free tiers throttle hard: pace requests (rpm) and cap concurrent calls so we queue instead of hammering a 429.
    rpm: float | None = None
    max_concurrent: int | None = None
    _pacer: Any = None

    def pacer(self) -> "_Pacer":
        if self._pacer is None:
            self._pacer = _Pacer(self.rpm, self.max_concurrent)
        return self._pacer

    def healthy(self, now: float) -> bool:
        return now >= self.unhealthy_until


class _Pacer:
    """Async context manager: at most `max_concurrent` calls in flight and at least 60/rpm seconds between starts."""

    def __init__(self, rpm: float | None, max_concurrent: int | None):
        self.gap = 60.0 / rpm if rpm else 0.0
        self.sem = asyncio.Semaphore(max_concurrent) if max_concurrent else None
        self.lock = asyncio.Lock()
        self.next_at = 0.0

    async def __aenter__(self):
        if self.sem:
            await self.sem.acquire()
        if self.gap:
            async with self.lock:
                now = time.monotonic()
                wait = max(0.0, self.next_at - now)
                self.next_at = max(now, self.next_at) + self.gap
            if wait:
                await asyncio.sleep(wait)
        return self

    async def __aexit__(self, *exc):
        if self.sem:
            self.sem.release()


class ModelRouter:
    BREAKER_FAILURES = 3
    BREAKER_COOLDOWN_S = 60.0

    def __init__(self, profiles: list[Profile], clock=time.monotonic):
        if not profiles:
            raise ValueError("ModelRouter needs at least one profile")
        self.profiles = profiles
        self.clock = clock
        self.escalations: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ selection
    def _requirement(self, model: str | None, purpose: str) -> tuple[Tier, bool]:
        tier, strict = PURPOSE_POLICY.get(purpose, DEFAULT_POLICY)
        if model and model.startswith("tier:"):          # a role or caller can raise/lower the bar explicitly
            try:
                tier = Tier.parse(model.split(":", 1)[1])
            except KeyError:
                log.warning("unknown tier alias %r ignored", model)
        return tier, strict

    def candidates(self, tier: Tier, strict: bool, needs_tools: bool) -> list[Profile]:
        now = self.clock()
        pool = [p for p in self.profiles if p.healthy(now) and (p.supports_tools or not needs_tools)]
        capable = sorted((p for p in pool if p.tier >= tier), key=lambda p: (p.tier, p.cost))
        if capable or strict:
            return capable                                # cheapest sufficient first, then upward = the escalation path
        return sorted(pool, key=lambda p: (-p.tier, p.cost))   # relaxed purposes: best effort

    async def _chain(self, tier: Tier, strict: bool, needs_tools: bool) -> list[Profile]:
        """Candidates for a call. With LLM_WAIT_FOR_QUOTA_S > 0 (the lab on free tiers) a call whose capable models are
        all resting waits for the earliest one to return instead of failing; the default is to fail fast, because a
        production run should end with a stored reason and be continued, not hang."""
        try:
            budget = float(os.getenv("LLM_WAIT_FOR_QUOTA_S", "0") or 0)
        except ValueError:
            budget = 0.0
        while True:
            chain = self.candidates(tier, strict, needs_tools)
            if chain or budget <= 0:
                return chain
            now = self.clock()
            resting = [p.unhealthy_until for p in self.profiles
                       if p.tier >= tier and (p.supports_tools or not needs_tools) and p.unhealthy_until > now]
            if not resting:
                return chain
            wait = min(resting) - now + 0.5
            if wait > budget:
                return chain
            budget -= wait
            metrics.inc("llm_waited_for_quota")
            await asyncio.sleep(wait)

    # ------------------------------------------------------------------ calls
    async def complete(self, *, system: str, messages: list[Message], tools: list[ToolDef] | None = None,
                       model: str | None = None, max_tokens: int = 4096, tool_choice: Any = "auto",
                       purpose: str = "") -> LLMResponse:
        tier, strict = self._requirement(model, purpose)
        forced = bool(tools) and tool_choice not in ("auto", "none", "")
        chain = await self._chain(tier, strict, needs_tools=bool(tools))
        last: Exception | None = None
        for i, p in enumerate(chain):
            try:
                async with p.pacer():
                    r = await p.llm.complete(system=system, messages=messages, tools=tools, model=p.model_id,
                                             max_tokens=max_tokens, tool_choice=tool_choice, purpose=purpose)
            except LLMError as e:
                last = e
                self._failed(p, purpose, f"error: {e}", i, len(chain), getattr(e, "retry_after", None))
                continue
            if forced and not r.tool_calls:                # capability failure: asked for a tool call, got prose
                last = LLMError(f"{p.name} ignored a forced tool call")
                self._failed(p, purpose, "ignored forced tool call", i, len(chain))
                continue
            self._ok(p, r.usage, purpose, escalated=i > 0)
            return r
        raise LLMError(f"no capable model for purpose={purpose or '?'} tier={tier.name.lower()}"
                       + (f": {last}" if last else ""), retryable=bool(last and getattr(last, "retryable", False)))

    async def structured(self, *, system: str, messages: list[Message], schema: type[BaseModel],
                         model: str | None = None, max_tokens: int = 4096, purpose: str = "") -> Any:
        tier, strict = self._requirement(model, purpose)
        chain = await self._chain(tier, strict, needs_tools=True)
        last: Exception | None = None
        for i, p in enumerate(chain):
            try:
                async with p.pacer():
                    out = await p.llm.structured(system=system, messages=messages, schema=schema, model=p.model_id,
                                                 max_tokens=max_tokens, purpose=purpose)
            except (LLMError, ValidationError, ValueError) as e:
                last = e
                self._failed(p, purpose, f"{type(e).__name__}: {e}", i, len(chain), getattr(e, "retry_after", None))
                continue
            self._ok(p, Usage(), purpose, escalated=i > 0)
            return out
        raise LLMError(f"no capable model for structured purpose={purpose or '?'} tier={tier.name.lower()}"
                       + (f": {last}" if last else ""))

    # ------------------------------------------------------------------ bookkeeping
    def _ok(self, p: Profile, usage: Usage, purpose: str, escalated: bool) -> None:
        p.failures = 0
        p.calls += 1
        p.usage.add(usage)
        metrics.inc("llm_calls", model=p.name, purpose=purpose or "unknown")
        if escalated:
            p.escalated_from += 1

    def _failed(self, p: Profile, purpose: str, why: str, idx: int, total: int, retry_after: float | None = None) -> None:
        p.failures += 1
        if retry_after and retry_after > 60:        # quota exhausted: stop sending traffic until it returns (cap 24 h)
            p.unhealthy_until = self.clock() + min(float(retry_after), 86400.0)
            metrics.inc("llm_quota_exhausted", model=p.name)
        if p.failures >= self.BREAKER_FAILURES:
            p.unhealthy_until = self.clock() + self.BREAKER_COOLDOWN_S
            metrics.inc("llm_breaker_open", model=p.name)
        nxt = idx + 1 < total
        self.escalations.append({"model": p.name, "purpose": purpose, "why": why[:200], "escalated": nxt})
        metrics.inc("llm_escalations" if nxt else "llm_exhausted", model=p.name, purpose=purpose or "unknown")
        log.warning("model %s failed for %s (%s)%s", p.name, purpose, why[:120], "; escalating" if nxt else "")

    # ------------------------------------------------------------------ probing and status
    async def probe(self) -> list[dict[str, Any]]:
        """Check each model can actually do forced tool calling; cap those that cannot to tool-free jobs."""
        tool = ToolDef("echo", "Echo a number back.", {"type": "object", "properties": {"value": {"type": "integer"}},
                                                         "required": ["value"]})
        out = []
        for p in self.profiles:
            ok, why, transient = False, "", False
            try:
                r = await p.llm.complete(system="You must call the echo tool.", tools=[tool], model=p.model_id,
                                         messages=[Message("user", "Call echo with value 7.")], max_tokens=200,
                                         tool_choice="any", purpose="probe")
                ok = bool(r.tool_calls) and r.tool_calls[0].name == "echo" and r.tool_calls[0].args.get("value") == 7
                why = "" if ok else "did not produce a correct echo(7) call"
            except Exception as e:  # noqa: BLE001 - a probe must never raise
                why = f"{type(e).__name__}: {e}"
                # A rate limit or brief outage says nothing about capability: keep the declared tier, rest the model
                # briefly. Any other error (unreachable host, bad request) benches it for longer.
                transient = bool(getattr(e, "retryable", False))
                p.unhealthy_until = self.clock() + (60.0 if transient else 300.0)
            p.supports_tools = ok or transient
            if not ok and not transient and p.tier > Tier.LIGHT:
                log.warning("model %s failed the tool-call probe (%s); capped to light, tool-free jobs", p.name, why)
                p.tier = Tier.LIGHT
            out.append({"model": p.name, "tools_ok": ok, "detail": why})
        return out

    def status(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [{"name": p.name, "model": p.model_id, "tier": p.tier.name.lower(), "tools": p.supports_tools,
                 "healthy": p.healthy(now), "calls": p.calls, "failures": p.failures,
                 "input_tokens": p.usage.input_tokens, "output_tokens": p.usage.output_tokens}
                for p in self.profiles]

    @property
    def usage(self) -> Usage:
        u = Usage()
        for p in self.profiles:
            u.add(p.usage)
        return u


def load_router(path: str) -> ModelRouter:
    """Build a router from a YAML list of models (see models.example.yaml). Secrets come from env vars."""
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    profiles: list[Profile] = []
    for m in cfg.get("models", []):
        key = os.getenv(m["api_key_env"], "") if m.get("api_key_env") else ""
        if m.get("api_key_env") and not key:
            log.warning("model %s skipped: env %s is not set", m.get("name"), m["api_key_env"])
            continue
        # Spend guard: OpenRouter bills per token unless the model id ends in `:free`. A paid model needs an
        # explicit `allow_paid: true` in the config, so a typo or a copied id can never spend money silently.
        if "openrouter.ai" in m.get("base_url", "") and not str(m.get("model", "")).endswith(":free") \
                and not m.get("allow_paid"):
            log.warning("model %s skipped: OpenRouter model %s is not a :free model (set allow_paid: true to use it)",
                        m.get("name"), m.get("model"))
            continue
        if m.get("provider", "openai") == "anthropic":
            from .anthropic_llm import AnthropicLLM
            llm: LLM = AnthropicLLM(api_key=key or None, default_model=m["model"])
        else:
            from .openai_compat import OpenAICompatLLM
            llm = OpenAICompatLLM(m["base_url"], key or "not-needed", default_model=m["model"])
        profiles.append(Profile(m["name"], llm, m["model"], Tier.parse(m.get("tier", "standard")),
                                float(m.get("cost", 1.0)), rpm=m.get("rpm"), max_concurrent=m.get("max_concurrent")))
    if not profiles:
        raise ValueError(f"no usable models in {path}")
    return ModelRouter(profiles)

"""The tool gateway: the single choke point for every tool call.

    run guard -> mutation guard -> safety (P9, command tools only) -> cache -> execute -> redact -> cap -> record

* Run guard: a call made for a run whose status is no longer `running` (an abandoned task that
  ignored cancellation after the wall-clock limit) is refused without executing or recording.

* Mutating tools are refused unless `ctx.allow_mutating` (set only by the effect executor);
  read-only is enforced here by tool metadata, never by prompt wording.
* Safety runs for tools whose input schema has a `command` property; every safety layer fails closed.
* Cache: only `cacheable and not mutates`, run-scoped, TTL from Settings. Any cache error is a
  miss (fail open): the cache only saves time, losing it must not lose the call.
* Execute: per-tool timeout, wrapped in `ctx.progress.bounded(...)` so the liveness watchdog
  knows a slow call is legitimate; exceptions become error results, never raise into the agent.
* Redact (deterministic, fails closed with a metric: a redactor error withholds the output) BEFORE the cap, so the summariser, the
  cache, the DB and the journal only ever see redacted text.
* Record: a `tool_calls` row (args redacted, args_hash of the original args so continuations
  can recognise completed calls) plus a journal event. Bookkeeping failures are logged and
  counted but do not fail the call: the evidence still reaches the investigator.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from .. import metrics
from ..config import Settings
from ..db import Database
from ..journal import Journal
from ..llm.base import LLM
from ..providers.base import CallContext, ProviderRegistry, ToolProvider, ToolResult, ToolSpec
from ..safety.pipeline import SafetyPipeline, command_of, is_command_tool
from ..safety.policy import PolicyStore
from ..safety.output_rail import MARKER_PREFIX, mark_tool_output, marker
from ..safety.redaction import redact, redact_obj
from ..safety.verdict import LAYER_MUTATION_GUARD, Verdict
from ..util import args_hash
from .cache import ToolCache, cache_key
from .cap import OutputCapper
from ..telemetry import traced

log = logging.getLogger("nightwatch.gateway")
LAYER_RUN_GUARD = "run_guard"

EXCERPT_CHARS = 500


def _error(msg: str) -> ToolResult:
    return ToolResult(json.dumps({"success": False, "error": msg}), is_error=True)


def _refusal(v: Verdict) -> ToolResult:
    body = {"success": False, "refused": True, "layer": v.layer, "rule_id": v.rule_id,
            "error": f"blocked by the {v.layer} safety layer ({v.rule_id}): {v.reason}. "
                     "Use a read-only alternative or record this as a gap in your findings."}
    return ToolResult(json.dumps(body), is_error=True, refused=True,
                      meta={"layer": v.layer, "rule_id": v.rule_id})


class Gateway:
    """Production `providers.ToolGateway`."""

    def __init__(self, registry: ProviderRegistry, llm: LLM, db: Database | None, settings: Settings, *,
                 journal: Journal | None = None, cache: ToolCache | Any | None = None,
                 policy_store: PolicyStore | None = None, safety: SafetyPipeline | None = None):
        self.registry = registry
        self.llm = llm
        self.db = db
        self.settings = settings
        self.journal = journal or (Journal(db) if db is not None else None)
        self.cache = cache if cache is not None else (ToolCache(db, settings.tool_cache_ttl_s) if db else None)
        self.safety = safety or SafetyPipeline(llm=llm, settings=settings,
                                               policy_store=policy_store or PolicyStore(db))
        self.capper = OutputCapper(llm, settings)

    # --- ToolGateway protocol ---
    def specs_for(self, capabilities: list[str]) -> list[ToolSpec]:
        return self.registry.read_only_specs(capabilities)

    def available_capabilities(self) -> set[str]:
        return self.registry.available_capabilities()

    @traced("tool.call", attrs=lambda self, ctx, tool, args: {"nightwatch.tool": tool, "nightwatch.agent": ctx.agent_id, "nightwatch.run_id": ctx.run_id},
            result_attrs=lambda r: {"nightwatch.cached": r.cached, "nightwatch.refused": r.refused, "nightwatch.error": r.is_error,
                                    "nightwatch.block_layer": (r.meta or {}).get("layer")})
    async def call(self, ctx: CallContext, tool: str, args: dict[str, Any]) -> ToolResult:
        started = datetime.now(timezone.utc)
        args = args if isinstance(args, dict) else {}
        spec = self.registry.spec(tool)
        provider = self.registry.provider_for(tool)
        if spec is None or provider is None:
            res = _error(f"unknown tool {tool!r}")
            await self._record(ctx, tool, args, res, started, mutates=False)
            return res

        # 0. run guard: a run that is no longer `running` (timed out, failed, swept) may still have an
        #    abandoned task alive in the background; it gets no more tool calls.
        if not ctx.allow_mutating and await self._run_finished(ctx):
            v = Verdict.block(LAYER_RUN_GUARD, "run_guard.run_not_running",
                              "this investigation run has ended; no further tool calls are made for it")
            metrics.inc("safety_blocks", layer=LAYER_RUN_GUARD)
            return _refusal(v)

        # 1. mutation guard (metadata, not prompt)
        if spec.mutates and not ctx.allow_mutating:
            v = Verdict.block(LAYER_MUTATION_GUARD, "mutation_guard.mutating_tool",
                              "mutating tools are not available to investigators")
            metrics.inc("safety_blocks", layer=LAYER_MUTATION_GUARD)
            return await self._refuse(ctx, spec, tool, args, v, started)

        # 2. safety pipeline for command-executing tools
        if is_command_tool(spec):
            v = await self.safety.check_command(ctx, tool, command_of(args))
            if not v.allowed:
                return await self._refuse(ctx, spec, tool, args, v, started)

        # 3. cache
        key = None
        if spec.cacheable and not spec.mutates and self.cache is not None:
            key = cache_key(tool, args)
            hit = await self._cache_get(ctx, key)
            if hit is not None:
                metrics.inc("tool_cache_hits", tool=tool)
                res = ToolResult(str(hit.get("content", "")), is_error=bool(hit.get("is_error")),
                                 cached=True, meta=dict(hit.get("meta") or {}))
                await self._record(ctx, tool, args, res, started, mutates=spec.mutates)
                return res
            metrics.inc("tool_cache_misses", tool=tool)

        # 4. execute -> 5. redact -> 6. cap
        raw = await self._execute(ctx, spec, provider, tool, args)
        content = redact(raw.content, max_chars=self.settings.output_max_summary_input)
        ctx.progress.progress()
        # injection tripwire: mark instruction-like records as untrusted (never blocks; fails open, see output_rail)
        content, suspected = await mark_tool_output(content, tool=tool, journal=ctx.journal or self.journal,
                                                    run_id=ctx.run_id, agent_id=ctx.agent_id)
        content = await self.capper.cap(content, tool)
        if suspected and MARKER_PREFIX not in content:     # the cap's summary may have dropped the markers
            content = marker("see-markers") + content
        res = ToolResult(content, is_error=raw.is_error, refused=raw.refused, meta=redact_obj(dict(raw.meta)))
        if suspected:
            res.meta["injection_suspected"] = True

        if key is not None and not res.is_error:
            await self._cache_put(ctx, key, {"content": res.content, "is_error": False, "meta": res.meta})
        # 7. record
        await self._record(ctx, tool, args, res, started, mutates=spec.mutates)
        return res

    # --- steps ---
    async def _run_finished(self, ctx: CallContext) -> bool:
        db = self.db or ctx.db
        if db is None or ctx.run_id is None:
            return False
        try:
            status = await db.fetchval("SELECT status FROM runs WHERE id=$1", ctx.run_id)
        except Exception as e:
            # fail open: the guard only stops abandoned work; a DB blip must not blind a live run
            metrics.inc("tool_run_guard_errors")
            log.warning("run status check failed (%s)", type(e).__name__)
            return False
        return status is not None and status != "running"

    async def _execute(self, ctx: CallContext, spec: ToolSpec, provider: ToolProvider, tool: str,
                       args: dict[str, Any]) -> ToolResult:
        ctx.progress.progress()
        try:
            with ctx.progress.bounded(spec.timeout_s, f"tool {tool}"):
                res = await asyncio.wait_for(provider.call(tool, args, ctx), timeout=spec.timeout_s)
        except TimeoutError:
            res = _error(f"tool timed out after {spec.timeout_s:g}s")
        except Exception as e:
            # A provider bug becomes an error result; the message is redacted with the rest.
            res = _error(f"tool failed: {type(e).__name__}: {e}")
        finally:
            ctx.progress.progress()
        if not isinstance(res, ToolResult):
            res = _error(f"tool returned {type(res).__name__}, expected ToolResult")
        return res

    async def _cache_get(self, ctx: CallContext, key: str) -> dict[str, Any] | None:
        try:
            hit = await self.cache.get(ctx.run_id, key)
            return hit if isinstance(hit, dict) else None
        except Exception as e:
            metrics.inc("tool_cache_errors", op="get")      # fail open: fall through to a real call
            log.warning("tool cache get failed (%s); calling the tool", type(e).__name__)
            return None

    async def _cache_put(self, ctx: CallContext, key: str, value: dict[str, Any]) -> None:
        try:
            await self.cache.put(ctx.run_id, key, value)
        except Exception as e:
            metrics.inc("tool_cache_errors", op="put")
            log.warning("tool cache put failed (%s)", type(e).__name__)

    async def _refuse(self, ctx: CallContext, spec: ToolSpec, tool: str, args: dict[str, Any], v: Verdict,
                      started: datetime) -> ToolResult:
        res = _refusal(v)
        journal = ctx.journal or self.journal
        if journal is not None:
            await journal.append(ctx.run_id, "safety_block", {
                "agent_id": ctx.agent_id, "role": ctx.role, "tool": tool, "args_hash": args_hash(tool, args),
                "layer": v.layer, "rule_id": v.rule_id, "reason": redact(v.reason)[:300],
                "command": redact(command_of(args) or "")[:300]})
        await self._record(ctx, tool, args, res, started, mutates=spec.mutates)
        return res

    async def _record(self, ctx: CallContext, tool: str, args: dict[str, Any], res: ToolResult,
                      started: datetime, *, mutates: bool) -> None:
        ah = args_hash(tool, args)
        excerpt = redact(res.content)[:EXCERPT_CHARS]   # redact whole, then cut (never cut a secret in half)
        metrics.inc("tool_calls", tool=tool)
        db = self.db or ctx.db
        if db is not None:
            try:
                await db.execute(
                    "INSERT INTO tool_calls(run_id, incident_id, agent_id, tool, args_hash, args, started_at,"
                    " ended_at, is_error, cached, output_excerpt, mutates)"
                    " VALUES($1,$2,$3,$4,$5,$6,$7,clock_timestamp(),$8,$9,$10,$11)",
                    ctx.run_id, ctx.incident_id, ctx.agent_id, tool, ah, redact_obj(args), started,
                    res.is_error, res.cached, excerpt, mutates)
            except Exception as e:
                metrics.inc("tool_record_errors")
                log.warning("recording tool call failed (%s)", type(e).__name__)
        journal = ctx.journal or self.journal
        if journal is not None:
            await journal.append(ctx.run_id, "tool_call", {
                "agent_id": ctx.agent_id, "tool": tool, "args_hash": ah, "is_error": res.is_error,
                "cached": res.cached, "refused": res.refused, "chars": len(res.content),
                **({"layer": res.meta.get("layer"), "rule_id": res.meta.get("rule_id")} if res.refused else {})})

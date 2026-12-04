"""Bare-bones gateway for early development and unit tests of agent code.

It enforces only the non-negotiable rule (mutating tools are refused) and records calls.
The production gateway (safety -> cache -> execute -> redact -> cap -> record) lives in
`nightwatch.gateway`; both satisfy `ToolGateway`.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from ..util import args_hash
from .base import CallContext, ProviderRegistry, ToolResult, ToolSpec


class SimpleGateway:
    def __init__(self, registry: ProviderRegistry):
        self.registry = registry
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def specs_for(self, capabilities: list[str]) -> list[ToolSpec]:
        return self.registry.read_only_specs(capabilities)

    def available_capabilities(self) -> set[str]:
        return self.registry.available_capabilities()

    async def call(self, ctx: CallContext, tool: str, args: dict[str, Any]) -> ToolResult:
        spec = self.registry.spec(tool)
        provider = self.registry.provider_for(tool)
        if spec is None or provider is None:
            return ToolResult(json.dumps({"success": False, "error": f"unknown tool {tool!r}"}), is_error=True)
        if spec.mutates and not ctx.allow_mutating:
            return ToolResult(json.dumps({"success": False, "error": "mutating tools are not available"}),
                              is_error=True, refused=True, meta={"layer": "mutation_guard"})
        self.calls.append((tool, args))
        ctx.progress.progress()
        try:
            with ctx.progress.bounded(spec.timeout_s, f"tool {tool}"):
                res = await asyncio.wait_for(provider.call(tool, args, ctx), timeout=spec.timeout_s)
        except asyncio.TimeoutError:
            res = ToolResult(json.dumps({"success": False, "error": "tool timed out"}), is_error=True)
        ctx.progress.progress()
        if ctx.db is not None:
            await ctx.db.execute(
                "INSERT INTO tool_calls(run_id, incident_id, agent_id, tool, args_hash, args, ended_at, is_error,"
                " output_excerpt, mutates) VALUES($1,$2,$3,$4,$5,$6,clock_timestamp(),$7,$8,$9)",
                ctx.run_id, ctx.incident_id, ctx.agent_id, tool, args_hash(tool, args), args,
                res.is_error, res.content[:500], spec.mutates)
        return res

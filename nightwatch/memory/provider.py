"""`incident_memory_search`: the read-only tool that lets an investigator look at what past incidents were
concluded to be. Capability tag `history`.

The result is advice to test, not an answer: each prior root cause is fenced as untrusted model-written text
and neutralised, and the tool description says so. A prior incident never replaces fresh evidence.
"""
from __future__ import annotations

import json
from typing import Any

from ..providers.base import CallContext, ToolResult, ToolSpec
from ..safety import wrap_untrusted
from . import store

SPEC = ToolSpec(
    name="incident_memory_search",
    description=("Search notes about earlier incidents of this organisation (root cause, trust, age). A prior incident "
                 "is a hypothesis to test with current evidence, never a conclusion; recall 'strong' only means a "
                 "trusted note clearly outranks the others."),
    input_schema={"type": "object",
                  "properties": {"query": {"type": "string", "description": "symptoms, error text or service names"},
                                 "service": {"type": "string", "description": "optional: only incidents of this service"}},
                  "required": ["query"]},
    capability="history", category="knowledge", mutates=False, cacheable=True, timeout_s=15.0)


class MemoryProvider:
    name = "memory"
    tools = [SPEC]

    def __init__(self, db, settings: Any = None):
        self.db, self.settings = db, settings

    async def call(self, tool: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        if tool != SPEC.name:
            return ToolResult(json.dumps({"success": False, "error": f"unknown tool {tool!r}"}), is_error=True)
        query, service = args.get("query"), args.get("service")
        if not isinstance(query, str) or not query.strip():
            return ToolResult(json.dumps({"success": False, "error": "query must be a non-empty string"}), is_error=True)
        if not store.enabled():
            return ToolResult(json.dumps({"count": 0, "results": [], "recall": "none", "note": "incident memory is disabled"}))
        found = await store.search(self.db, ctx.org, query[:500], service=service if isinstance(service, str) else None,
                                   exclude_incident=ctx.incident_id, settings=self.settings)
        rows = [r.pop("_row") for r in found["results"]]
        for r in found["results"]:
            # Prior text is model-written: fence it so it reads as data, whatever it says.
            r["root_cause"] = wrap_untrusted(r["root_cause"], "memory")
            if r["resolution"]:
                r["resolution"] = wrap_untrusted(r["resolution"], "memory")
        await store.record_uses(self.db, rows)
        return ToolResult(json.dumps(found, default=str))

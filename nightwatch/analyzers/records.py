"""Collect the records investigators actually saw, without any extra tool or network call.

`RecordingGateway` wraps the run's gateway and keeps a copy of every record in each successful JSON tool
result (`{"results": [{"id": ...}, ...]}`). It sees exactly what the investigators saw: output that was
already redacted and capped by the gateway. Recording fails OPEN: a parse problem only means the analyzers
see fewer records, it never changes or blocks the tool result handed back to the investigator.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from .. import metrics
from ..providers.base import CallContext, ToolResult
from .base import Records, as_dict

log = logging.getLogger("nightwatch.analyzers")

MAX_RECORDS = 5000                # per run; bounds memory on a run that pulls huge result sets
BUCKET = {"logs": "logs", "metrics": "metrics", "runtime_state": "k8s", "change_history": "changes"}


def _bucket_by_shape(r: dict) -> str:
    if isinstance(r.get("points"), list):
        return "metrics"
    if "message" in r and "ts" in r:
        return "logs"
    if "kind" in r and isinstance(r.get("status"), dict):
        return "k8s"
    if "sha" in r or "deployed" in r:
        return "changes"
    return "other"


def ingest(records: Records, content: str, capability: str | None) -> int:
    """Add the records of one tool result to `records` (deduplicated by id). Returns how many were added."""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return 0                  # summarized or plain-text output: nothing structured to analyze
    rows = as_dict(data).get("results")
    if not isinstance(rows, list):
        return 0
    seen = set(records.capability)
    added = 0
    for r in rows:
        if len(records.capability) >= MAX_RECORDS:
            metrics.inc("analyzer_records_dropped")
            break
        if not isinstance(r, dict) or not isinstance(r.get("id"), str) or r["id"] in seen:
            continue
        bucket = BUCKET.get(capability or "") or _bucket_by_shape(r)
        getattr(records, bucket).append(r)
        records.capability[r["id"]] = capability or bucket
        seen.add(r["id"])
        added += 1
    return added


class RecordingGateway:
    """Transparent ToolGateway wrapper. Everything except `call` is delegated untouched."""

    def __init__(self, inner: Any, records: Records | None = None):
        self._inner = inner
        self.records = records if records is not None else Records()

    def specs_for(self, capabilities: list[str]):
        return self._inner.specs_for(capabilities)

    def available_capabilities(self) -> set[str]:
        return self._inner.available_capabilities()

    def __getattr__(self, name: str) -> Any:          # anything else the wrapped gateway offers
        return getattr(self._inner, name)

    def _capability(self, tool: str) -> str | None:
        try:
            caps = sorted(self._inner.available_capabilities())
            return next((s.capability for s in self._inner.specs_for(caps) if s.name == tool), None)
        except Exception:
            return None

    async def call(self, ctx: CallContext, tool: str, args: dict[str, Any]) -> ToolResult:
        result = await self._inner.call(ctx, tool, args)
        try:
            if not (result.is_error or result.refused):
                ingest(self.records, result.content, self._capability(tool))
        except Exception:         # fail open: recording is an observer, never part of the tool path
            log.exception("record capture failed for %s", tool)
            metrics.inc("analyzer_record_error")
        return result

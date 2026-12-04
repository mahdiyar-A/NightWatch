"""Append-only run journal. Replay, audit, recovery and the benchmark all read this."""
from __future__ import annotations

import logging
from typing import Any

from .db import Database

log = logging.getLogger("nightwatch.journal")


class Journal:
    def __init__(self, db: Database):
        self.db = db

    async def append(self, run_id: int | None, kind: str, payload: dict[str, Any] | None = None) -> int | None:
        """Record an event. Journal failures must never take down the work being journaled.

        Payloads are redacted here (values by content and by key), so no caller can put a
        secret into the append-only `run_events` table by forgetting to."""
        try:
            from .safety.redaction import redact_obj      # lazy: avoids an import cycle via safety/__init__
            payload = redact_obj(payload or {})
            return await self.db.fetchval(
                "INSERT INTO run_events(run_id, kind, payload) VALUES($1,$2,$3) RETURNING id",
                run_id if run_id is not None else 0, kind, payload or {})
        except Exception:
            log.exception("journal append failed kind=%s", kind)
            return None

    async def events(self, run_id: int, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            rows = await self.db.fetch(
                "SELECT id, ts, kind, payload FROM run_events WHERE run_id=$1 AND kind=$2 ORDER BY id", run_id, kind)
        else:
            rows = await self.db.fetch(
                "SELECT id, ts, kind, payload FROM run_events WHERE run_id=$1 ORDER BY id", run_id)
        return [dict(r) for r in rows]

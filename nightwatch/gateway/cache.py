"""Run-scoped tool result cache in Postgres (`tool_cache`).

key = sha256(tool + canonical sorted-key JSON args); rows are scoped to one run (the stored
primary key is prefixed with the run id) and expire after `tool_cache_ttl_s`. Callers treat
every cache error as a miss: the cache is an optimisation, never a dependency.
"""
from __future__ import annotations

from typing import Any

from ..db import Database
from ..util import canonical_json, sha256_hex


def cache_key(tool: str, args: dict[str, Any]) -> str:
    return sha256_hex(tool + canonical_json(args))


# Expired rows are purged opportunistically, every PURGE_EVERY puts, at most PURGE_BATCH rows at a
# time (bounded work on the request path; enough to outpace inserts).
PURGE_EVERY = 50
PURGE_BATCH = 500


class ToolCache:
    def __init__(self, db: Database, ttl_s: int):
        self.db = db
        self.ttl_s = ttl_s
        self._puts = 0

    async def purge_expired(self, limit: int = PURGE_BATCH) -> int:
        """Delete up to `limit` expired rows; returns how many were deleted."""
        return int(await self.db.fetchval(
            "WITH gone AS (DELETE FROM tool_cache WHERE key IN (SELECT key FROM tool_cache"
            " WHERE expires_at <= clock_timestamp() LIMIT $1) RETURNING 1) SELECT count(*) FROM gone",
            limit) or 0)

    @staticmethod
    def _row_key(run_id: int, key: str) -> str:
        return f"run:{run_id}:{key}"

    async def get(self, run_id: int, key: str) -> dict[str, Any] | None:
        return await self.db.fetchval(
            "SELECT value FROM tool_cache WHERE key=$1 AND expires_at > clock_timestamp()",
            self._row_key(run_id, key))

    async def put(self, run_id: int, key: str, value: dict[str, Any]) -> None:
        await self.db.execute(
            "INSERT INTO tool_cache(key, run_id, value, expires_at)"
            " VALUES($1, $2, $3, clock_timestamp() + make_interval(secs => $4))"
            " ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, expires_at=EXCLUDED.expires_at",
            self._row_key(run_id, key), run_id, value, float(self.ttl_s))
        self._puts += 1
        if self._puts % PURGE_EVERY == 1:
            try:
                await self.purge_expired()
            except Exception:  # noqa: BLE001 - housekeeping must not fail the put that succeeded
                pass

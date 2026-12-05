"""Budget arithmetic shared by admission and the drain loop. Always called under the org lock.

Everything is measured in the database's clock (`clock_timestamp()`), so several workers on
different hosts agree. The three budgets come straight from Settings:
  max_concurrent   in-flight runs at once
  max_per_hour     runs started in the last hour
  max_per_window   runs started in the last `window_seconds`
"""
from __future__ import annotations

import asyncpg

from ..config import Settings
from ..models import (REASON_CAPACITY, REASON_HOUR, REASON_WINDOW, SEVERITY_RANK)

# SQL twin of models.severity_rank (critical..info, unknown last). Generated, not retyped,
# so the two orderings cannot drift apart.
SEVERITY_RANK_SQL = ("CASE lower(coalesce(severity, '')) "
                     + " ".join(f"WHEN '{k}' THEN {v}" for k, v in SEVERITY_RANK.items())
                     + f" ELSE {max(SEVERITY_RANK.values()) + 1} END")


async def lock_org(conn: asyncpg.Connection, org: str) -> None:
    """Serialize admission decisions for one org for the rest of the transaction."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", org)


async def inflight_count(conn: asyncpg.Connection, settings: Settings, org: str,
                         exclude_id: int | None = None) -> int:
    """Runs currently using a slot. A dispatch nobody picked up for stale_dispatch_s, or a run
    older than stale_running_s, is NOT counted: the sweeper owns those, and counting a zombie
    forever would starve the org (fail open on capacity, closed on the other two budgets)."""
    return await conn.fetchval(
        """SELECT count(*) FROM incidents
            WHERE org=$1 AND id <> $2 AND (
                  (status='dispatched'
                     AND dispatched_at > clock_timestamp() - make_interval(secs => $3::float8))
               OR (status='running'
                     AND coalesce(dispatched_at, opened_at)
                         > clock_timestamp() - make_interval(secs => $4::float8)))""",
        org, exclude_id if exclude_id is not None else -1,
        float(settings.stale_dispatch_s), float(settings.stale_running_s))


async def _started_since(conn: asyncpg.Connection, org: str, seconds: float, exclude_id: int | None) -> int:
    # A reservation that failed to start has dispatched_at cleared, so it is not counted.
    return await conn.fetchval(
        """SELECT count(*) FROM incidents
            WHERE org=$1 AND id <> $2 AND dispatched_at IS NOT NULL
              AND dispatched_at > clock_timestamp() - make_interval(secs => $3::float8)""",
        org, exclude_id if exclude_id is not None else -1, float(seconds))


async def budget_usage(conn: asyncpg.Connection, settings: Settings, org: str) -> dict[str, int]:
    """The three budgets as used/limit pairs, counted exactly as budget_block_reason counts them (read-only)."""
    return {
        "window_used": await _started_since(conn, org, settings.window_seconds, None),
        "window_limit": settings.max_per_window, "window_seconds": settings.window_seconds,
        "concurrent_used": await inflight_count(conn, settings, org), "concurrent_limit": settings.max_concurrent,
        "hour_used": await _started_since(conn, org, 3600, None), "hour_limit": settings.max_per_hour,
    }


async def budget_block_reason(conn: asyncpg.Connection, settings: Settings, org: str,
                              exclude_id: int | None = None) -> str | None:
    """None when one more run may start now, else the queue reason code that explains why not."""
    if await inflight_count(conn, settings, org, exclude_id) >= settings.max_concurrent:
        return REASON_CAPACITY
    if await _started_since(conn, org, 3600, exclude_id) >= settings.max_per_hour:
        return REASON_HOUR
    if await _started_since(conn, org, settings.window_seconds, exclude_id) >= settings.max_per_window:
        return REASON_WINDOW
    return None

"""Sweeper: reclaims runs whose worker is gone.

Detection uses the DATABASE clock (`clock_timestamp()`), the one clock every worker and sweeper
shares, so process clock skew cannot make a healthy run look dead. Tests age rows by rewriting
`heartbeat_at` / `started_at` instead of sleeping.

  * heartbeat silent for sweep_dead_after_s  -> run failed, stop_reason `interrupted`
  * still running after stale_running_s       -> run failed, stop_reason `time_limit`
  * incident `dispatched` for stale_dispatch_s with no live run (worker never picked it up)
                                              -> incident unfinished, `interrupted`
The incident is parked as unfinished with the SAME stored reason, so the console can say
"interrupted" or "time limit" from data. Rows are claimed with FOR UPDATE SKIP LOCKED, so several
sweepers (one per API process) never double-process a run.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .. import metrics
from ..config import Settings
from ..db import Database

log = logging.getLogger("nightwatch.liveness")


@dataclass
class SweepResult:
    interrupted: list[int] = field(default_factory=list)       # run ids
    time_limit: list[int] = field(default_factory=list)        # run ids
    stale_dispatch: list[int] = field(default_factory=list)    # incident ids

    @property
    def total(self) -> int:
        return len(self.interrupted) + len(self.time_limit) + len(self.stale_dispatch)


async def _fail_runs(c, where: str, params: list, reason: str) -> list[int]:
    rows = await c.fetch(
        f"WITH victims AS (SELECT id FROM runs WHERE status='running' AND {where} "
        f"                 FOR UPDATE SKIP LOCKED) "
        f"UPDATE runs r SET status='failed', ended_at=clock_timestamp(), stop_reason='{reason}' "
        f"FROM victims WHERE r.id=victims.id RETURNING r.id, r.incident_id", *params)
    for r in rows:
        await c.execute("INSERT INTO run_events(run_id, kind, payload) VALUES($1,'run.swept',$2)",
                        r["id"], {"reason": reason})
        # Park the incident only if no OTHER live run is still working on it.
        await c.execute(
            "UPDATE incidents SET status='unfinished', unfinished_reason=$2 "
            "WHERE id=$1 AND status IN ('dispatched','running') "
            "AND NOT EXISTS (SELECT 1 FROM runs WHERE incident_id=$1 AND status='running')",
            r["incident_id"], reason)
        metrics.inc("runs_swept", reason=reason)
    return [r["id"] for r in rows]


async def sweep_once(db: Database, settings: Settings) -> SweepResult:
    res = SweepResult()
    async with db.transaction() as c:
        # Dead first: a silent worker is `interrupted` even if it is also over the wall clock.
        res.interrupted = await _fail_runs(
            c, "COALESCE(heartbeat_at, started_at) < clock_timestamp() - make_interval(secs => $1::float8)",
            [float(settings.sweep_dead_after_s)], "interrupted")
        res.time_limit = await _fail_runs(
            c, "started_at < clock_timestamp() - make_interval(secs => $1::float8)",
            [float(settings.stale_running_s)], "time_limit")
        rows = await c.fetch(
            "UPDATE incidents SET status='unfinished', unfinished_reason='interrupted' "
            "WHERE status='dispatched' "
            "AND dispatched_at < clock_timestamp() - make_interval(secs => $1::float8) "
            "AND NOT EXISTS (SELECT 1 FROM runs WHERE incident_id=incidents.id AND status='running') "
            "RETURNING id", float(settings.stale_dispatch_s))
        res.stale_dispatch = [r["id"] for r in rows]
    if res.total:
        log.warning("sweep reclaimed runs interrupted=%s time_limit=%s stale_dispatch=%s",
                    res.interrupted, res.time_limit, res.stale_dispatch)
    return res


async def sweeper_loop(db: Database, settings: Settings, stop: asyncio.Event | None = None) -> None:
    """Run sweep_once every sweep_interval_s until `stop` is set. A failing pass never ends the loop."""
    stop = stop or asyncio.Event()
    while not stop.is_set():
        try:
            await sweep_once(db, settings)
        except Exception:
            metrics.inc("sweeper_errors")
            log.exception("sweep pass failed; will retry")
        try:
            await asyncio.wait_for(stop.wait(), timeout=float(settings.sweep_interval_s))
        except asyncio.TimeoutError:
            pass

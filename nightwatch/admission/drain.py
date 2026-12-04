"""Drain loop: start queued incidents as budget frees up.

Each pass, per org: check the budget BEFORE touching the queue (a blocked org costs one cheap
count query, not a queue scan); if blocked, stamp the reason on every waiting row so the console
tells the truth; otherwise take the best queued incident (severity critical..info with unknown last,
then fresh before retrying within one severity, oldest, id: a critical that failed one start must not
wait behind every fresh incident of lower severity) with FOR UPDATE SKIP LOCKED so concurrent drainers
never take the same row, reserve it, and start it outside the transaction.
A pass is bounded: at most max_dispatches_per_pass starts and max_failed_per_pass failures, and an
incident that fails to start is skipped for the rest of the pass (it must not block the others).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .. import metrics
from ..config import Settings
from ..db import Database
from ..models import REASON_DISPATCH_FAILED, REASON_WAITING
from .budget import SEVERITY_RANK_SQL, budget_block_reason, lock_org
from .controller import StartRun, reserve, start_reserved
from .request import build_request

log = logging.getLogger("nightwatch.drain")


@dataclass
class DrainResult:
    started: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    abandoned: list[int] = field(default_factory=list)
    blocked_reason: str | None = None   # set if a budget stopped the pass (last org checked)


_NEXT_QUEUED = f"""
    SELECT id, queued_request FROM incidents
     WHERE org=$1 AND status='queued' AND NOT (id = ANY($2::bigint[]))
     ORDER BY {SEVERITY_RANK_SQL}, (start_attempts > 0), coalesce(queued_at, opened_at), id
     LIMIT 1 FOR UPDATE SKIP LOCKED"""


def _orphan(param: int) -> str:
    return f"status='new' AND opened_at < clock_timestamp() - make_interval(secs => ${param}::float8)"


def _stalled_reservation(param: int) -> str:
    """Admitted (`dispatched`) but no run was ever registered: the process died between reserving the slot and
    starting the run. A live starter registers its run within seconds, so past the guard nobody is starting it."""
    return (f"status='dispatched' AND dispatched_at < clock_timestamp() - make_interval(secs => ${param}::float8) "
            "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.incident_id=incidents.id AND r.started_at >= incidents.dispatched_at)")


async def _rescue_orphans(db: Database, settings: Settings, org: str) -> None:
    """An incident stuck in `new` (the process died between storing it and admitting it) would
    otherwise never start. Past the redispatch guard nobody can still be admitting it, so queue it;
    the drain below then orders and starts it like any other waiting incident."""
    async with db.transaction() as conn:
        await lock_org(conn, org)
        n = await conn.execute(
            f"""UPDATE incidents SET status='queued', queue_reason='{REASON_WAITING}',
                       queued_at=coalesce(queued_at, clock_timestamp())
                 WHERE org=$1 AND {_orphan(2)}""", org, float(settings.redispatch_guard_s))
        if not n.endswith(" 0"):
            log.warning("drain rescued orphaned incidents for org %s (%s)", org, n)
        # A crash-looping start must not retry forever: each stalled reservation costs one start attempt.
        r = await conn.execute(
            f"""UPDATE incidents SET start_attempts=start_attempts+1,
                       status=CASE WHEN start_attempts+1 >= $3 THEN 'abandoned' ELSE 'queued' END,
                       queue_reason='{REASON_DISPATCH_FAILED}',
                       unfinished_reason=CASE WHEN start_attempts+1 >= $3 THEN 'error' ELSE unfinished_reason END,
                       queued_at=coalesce(queued_at, clock_timestamp())
                 WHERE org=$1 AND {_stalled_reservation(2)}""",
            org, float(settings.redispatch_guard_s), settings.max_start_attempts)
        if not r.endswith(" 0"):
            log.warning("drain reclaimed stalled dispatch reservations for org %s (%s)", org, r)


async def drain_org(db: Database, settings: Settings, org: str, *, start_run: StartRun) -> DrainResult:
    out = DrainResult()
    await _rescue_orphans(db, settings, org)
    skip: list[int] = []
    while (len(out.started) < settings.max_dispatches_per_pass
           and len(out.failed) < settings.max_failed_per_pass):
        async with db.transaction() as conn:
            await lock_org(conn, org)
            block = await budget_block_reason(conn, settings, org)
            if block:
                await conn.execute(
                    "UPDATE incidents SET queue_reason=$2 WHERE org=$1 AND status='queued' AND queue_reason IS DISTINCT FROM $2",
                    org, block)
                out.blocked_reason = block
                return out
            row = await conn.fetchrow(_NEXT_QUEUED, org, skip)
            if row is None:
                return out
            incident_id = row["id"]
            request = row["queued_request"] or await build_request(conn, incident_id)
            reserved_at = await reserve(conn, incident_id, request)

        res = await start_reserved(db, settings, incident_id, request, reserved_at, start_run=start_run, org=org)
        if res.started:
            out.started.append(incident_id)
        else:
            out.failed.append(incident_id)
            skip.append(incident_id)
            if res.decision == "abandoned":
                out.abandoned.append(incident_id)
    return out


async def drain_once(db: Database, settings: Settings, *, start_run: StartRun,
                     org: str | None = None) -> DrainResult:
    """One drain pass over one org, or over every org that has waiting incidents."""
    orgs = [org] if org else [r["org"] for r in await db.fetch(
        f"SELECT DISTINCT org FROM incidents WHERE status='queued' OR ({_orphan(1)}) OR ({_stalled_reservation(1)})",
        float(settings.redispatch_guard_s))]
    total = DrainResult()
    for o in orgs:
        r = await drain_org(db, settings, o, start_run=start_run)
        total.started += r.started
        total.failed += r.failed
        total.abandoned += r.abandoned
        total.blocked_reason = r.blocked_reason or total.blocked_reason
    metrics.inc("drain_passes_total")
    metrics.inc("drain_started_total", len(total.started))
    return total


async def drain_loop(db: Database, settings: Settings, *, start_run: StartRun,
                     stop: asyncio.Event, interval_s: float | None = None) -> None:
    """Run drain_once every drain_interval_s until `stop` is set. A failing pass is logged and the
    loop continues: the queue is durable, so the next pass picks up where this one stopped."""
    interval = interval_s if interval_s is not None else settings.drain_interval_s
    while not stop.is_set():
        try:
            await drain_once(db, settings, start_run=start_run)
        except Exception:  # noqa: BLE001
            log.exception("drain pass failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass

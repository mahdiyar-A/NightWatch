"""run_watched: heartbeat, watchdog cancel, wall clock + cleanup grace, give-up on a blocking call."""
import asyncio
import threading
import time

import pytest

from nightwatch.config import Settings
from nightwatch.db import Database
from nightwatch.liveness import (InvestigationStalled, ProgressTracker, RunTimeLimit, mark_run_failed,
                                 run_watched, FakeClock)
from test_liveness_helpers import inc_row, make_run, run_row

FAST = Settings().replace(heartbeat_s=0.05, stall_idle_s=0.3, bound_grace_s=0.2, cancel_grace_s=0.4,
                          cleanup_grace_s=0.5, run_timeout_s=30, sweep_dead_after_s=0.6)


async def test_heartbeat_writes_only_heartbeat_at_and_run_finishes_normally(db):
    inc, run = await make_run(db, heartbeat_age_s=100)
    before = await run_row(db, run)
    tracker = ProgressTracker(FAST)

    async def work():
        for _ in range(8):
            await asyncio.sleep(0.05)
            tracker.progress()
        return "done"

    assert await run_watched(work(), db=db, settings=FAST, run_id=run, tracker=tracker) == "done"
    after = await run_row(db, run)
    assert after["heartbeat_at"] > before["heartbeat_at"]
    assert after["deadline_at"] is not None and after["worker_id"]
    assert after["status"] == "running"                    # completing the run is the dispatcher's job
    assert after["started_at"] == before["started_at"]


async def test_stall_is_cancelled_and_stored_as_stalled(db):
    inc, run = await make_run(db)
    tracker = ProgressTracker(FAST)
    cleaned = []

    async def hung():
        try:
            await asyncio.sleep(30)                         # no progress, cooperative: cancel works
        finally:
            cleaned.append(1)

    t0 = time.monotonic()
    with pytest.raises(InvestigationStalled):
        await run_watched(hung(), db=db, settings=FAST, run_id=run, tracker=tracker)
    assert time.monotonic() - t0 < 3 and cleaned
    r, i = await run_row(db, run), await inc_row(db, inc)
    assert (r["status"], r["stop_reason"]) == ("failed", "stalled")
    assert (i["status"], i["unfinished_reason"]) == ("unfinished", "stalled")
    kinds = [e["kind"] for e in await db.fetch("SELECT kind FROM run_events WHERE run_id=$1", run)]
    assert "liveness.stall_detected" in kinds and "run.stopped" in kinds


async def test_long_bounded_call_is_not_killed(db):
    inc, run = await make_run(db)
    tracker = ProgressTracker(FAST)

    async def slow_tool():
        with tracker.bounded(1.0, "tool slow"):             # 0.3s idle window << 1.0s + 0.2s grace
            await asyncio.sleep(0.8)
        return "ok"

    assert await run_watched(slow_tool(), db=db, settings=FAST, run_id=run, tracker=tracker) == "ok"
    assert (await run_row(db, run))["stop_reason"] is None


async def test_wall_clock_limit_gives_cleanup_a_grace_and_marks_failed(db):
    inc, run = await make_run(db)
    tracker = ProgressTracker(FAST)
    saved = []

    async def endless():
        try:
            while True:
                await asyncio.sleep(0.02)
                tracker.progress()                          # busy and healthy, just too long
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)                        # cleanup: write the partial report
            saved.append("partial")
            return "partial report"

    with pytest.raises(RunTimeLimit) as ei:
        await run_watched(endless(), db=db, settings=FAST, run_id=run, tracker=tracker, timeout_s=0.4)
    assert saved == ["partial"] and ei.value.partial == "partial report"
    r, i = await run_row(db, run), await inc_row(db, inc)
    assert (r["status"], r["stop_reason"]) == ("failed", "time_limit")
    assert (i["status"], i["unfinished_reason"]) == ("unfinished", "time_limit")


async def test_wall_clock_marks_failed_even_if_task_ignores_cancel(db):
    inc, run = await make_run(db)
    tracker = ProgressTracker(FAST)
    stop = asyncio.Event()

    async def stubborn():
        while not stop.is_set():
            try:
                await asyncio.sleep(0.02)
                tracker.progress()
            except asyncio.CancelledError:
                pass                                        # swallows cancel

    t0 = time.monotonic()
    with pytest.raises(RunTimeLimit):
        await run_watched(stubborn(), db=db, settings=FAST.replace(cleanup_grace_s=0.3), run_id=run,
                          tracker=tracker, timeout_s=0.3)
    assert time.monotonic() - t0 < 2
    assert (await run_row(db, run))["stop_reason"] == "time_limit"
    stop.set()
    await asyncio.sleep(0.05)


async def test_injected_clock_drives_wall_limit_without_waiting(db):
    inc, run = await make_run(db)
    clock = FakeClock()
    s = FAST.replace(stall_idle_s=10_000, run_timeout_s=3600)
    tracker = ProgressTracker(s, clock)

    async def work():
        await asyncio.sleep(0.15)
        clock.advance(3601)                                 # an hour passes "instantly"
        await asyncio.sleep(30)

    t0 = time.monotonic()
    with pytest.raises(RunTimeLimit):
        await run_watched(work(), db=db, settings=s, run_id=run, tracker=tracker, clock=clock)
    assert time.monotonic() - t0 < 3


async def test_mark_run_failed_is_idempotent_and_keeps_first_reason(db):
    inc, run = await make_run(db)
    assert await mark_run_failed(db, run, "interrupted") is True
    assert await mark_run_failed(db, run, "stalled") is False
    assert (await run_row(db, run))["stop_reason"] == "interrupted"
    with pytest.raises(ValueError):
        await mark_run_failed(db, run, "made_up")


async def test_blocking_call_gives_up_stops_beating_and_sweeper_reclaims(db, database_url):
    """A synchronous blocking call cannot be cancelled from inside the process: the watchdog must stop
    beating on purpose, and the sweeper (another component) reclaims the run as interrupted."""
    from nightwatch.liveness import sweep_once
    inc, run = await make_run(db)
    outcome = {}

    def worker():                                           # its own loop + pool, like a real worker
        async def main():
            wdb = await Database.connect(database_url, min_size=1, max_size=3)
            tracker = ProgressTracker(FAST)

            async def blocking():
                time.sleep(2.5)                             # wedges this loop entirely
            try:
                await run_watched(blocking(), db=wdb, settings=FAST, run_id=run, tracker=tracker)
            except Exception as e:                          # noqa: BLE001
                outcome["exc"] = e
            finally:
                await wdb.close()
        asyncio.run(main())

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    reclaimed = None
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and reclaimed is None:
        await asyncio.sleep(0.1)
        res = await sweep_once(db, FAST)                    # dead_after 0.6s of silence
        if run in res.interrupted:
            reclaimed = time.monotonic()
    assert reclaimed is not None, "sweeper never reclaimed the wedged run"
    assert th.is_alive(), "reclaimed while the blocking call was still running (loop wedged)"
    r, i = await run_row(db, run), await inc_row(db, inc)
    assert (r["status"], r["stop_reason"]) == ("failed", "interrupted")
    assert (i["status"], i["unfinished_reason"]) == ("unfinished", "interrupted")
    beat_at = r["heartbeat_at"]
    th.join(timeout=10)
    assert isinstance(outcome.get("exc"), InvestigationStalled)   # worker later learns it was stalled
    assert (await run_row(db, run))["heartbeat_at"] == beat_at     # it never beat again
    assert (await run_row(db, run))["stop_reason"] == "interrupted"  # first stored reason is kept
    kinds = [e["kind"] for e in await db.fetch("SELECT kind FROM run_events WHERE run_id=$1", run)]
    assert "liveness.gave_up" in kinds

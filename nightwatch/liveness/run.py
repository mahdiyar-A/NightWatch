"""run_watched: run one investigation under heartbeat + watchdog + wall-clock limit.

Stop reasons are DATA: every abnormal end is written to `runs.stop_reason` and
`incidents.unfinished_reason` at the moment it happens (never inferred later from timestamps).
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import _thread
from typing import Any, Awaitable, Callable, TypeVar

from .. import metrics
from ..config import Settings
from ..db import Database
from ..models import UNFINISHED_REASONS
from .clock import Clock, SystemClock
from .heartbeat import HeartbeatThread
from .tracker import ProgressTracker
from .watchdog import Watchdog

log = logging.getLogger("nightwatch.liveness")
T = TypeVar("T")


class InvestigationStopped(Exception):
    reason = "error"

    def __init__(self, detail: str = "", partial: Any = None):
        super().__init__(f"{self.reason}: {detail}" if detail else self.reason)
        self.detail = detail
        self.partial = partial     # what the work returned while winding down, if anything


class InvestigationStalled(InvestigationStopped):
    reason = "stalled"


class RunTimeLimit(InvestigationStopped):
    reason = "time_limit"


class RunReclaimed(InvestigationStopped):
    """The sweeper already failed this run (heartbeat gap); the worker must stop working on it."""
    reason = "interrupted"


def _partial(task: "asyncio.Future[Any]") -> Any:
    if task.done() and not task.cancelled() and task.exception() is None:
        return task.result()
    return None


def interrupt_main_thread() -> None:
    """Optional `interrupt` hook for a worker whose event loop runs on the main thread.

    Raises KeyboardInterrupt there; it cannot wake a C-level blocking call, which is why the
    watchdog's real fail-safe is silence + sweeper, not this. Opt-in: never fired inside a server
    or test process that did not ask for it.
    """
    _thread.interrupt_main()


async def mark_run_failed(db: Database, run_id: int, reason: str, detail: str | None = None) -> bool:
    """Fail a RUNNING run and park its in-flight incident as unfinished, atomically.

    Conditional on status='running', so it is idempotent and a stop reason already stored
    (e.g. `interrupted` by the sweeper) is never overwritten. Returns True if this call did it.
    """
    if reason not in UNFINISHED_REASONS:
        raise ValueError(f"unknown stop reason {reason!r}")
    async with db.transaction() as c:
        row = await c.fetchrow(
            "UPDATE runs SET status='failed', ended_at=clock_timestamp(), stop_reason=$2 "
            "WHERE id=$1 AND status='running' RETURNING incident_id", run_id, reason)
        if row is None:
            return False
        await c.execute(
            "UPDATE incidents SET status='unfinished', unfinished_reason=$2 "
            "WHERE id=$1 AND status IN ('dispatched','running')", row["incident_id"], reason)
        await c.execute("INSERT INTO run_events(run_id, kind, payload) VALUES($1,'run.stopped',$2)",
                        run_id, {"reason": reason, "detail": detail})
    metrics.inc("runs_stopped", reason=reason)
    return True


async def run_watched(coro: Awaitable[T], *, db: Database, settings: Settings, run_id: int,
                      tracker: ProgressTracker, clock: Clock | None = None,
                      timeout_s: float | None = None,
                      interrupt: Callable[[], None] | None = None) -> T:
    """Run `coro` as the investigation of `run_id`.

    Returns its result. Raises InvestigationStalled / RunTimeLimit / RunReclaimed (after storing the
    stop reason) if liveness stopped it; any other exception from `coro` propagates untouched for
    the caller to classify. `tracker` must be the same object the work reports progress to.
    """
    clock = clock or SystemClock()
    loop = asyncio.get_running_loop()
    wall_s = float(settings.run_timeout_s if timeout_s is None else min(timeout_s, settings.run_timeout_s))
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    await db.execute(
        "UPDATE runs SET heartbeat_at=clock_timestamp(), worker_id=$2, "
        "deadline_at=clock_timestamp()+make_interval(secs => $3::float8) WHERE id=$1",
        run_id, worker_id, wall_s)

    task = asyncio.ensure_future(coro)
    wd = Watchdog(tracker, settings, cancel=lambda: loop.call_soon_threadsafe(task.cancel),
                  is_done=task.done, interrupt=interrupt, clock=clock)
    hb = HeartbeatThread(db.url, run_id, settings.heartbeat_s, watchdog=wd,
                         on_run_gone=lambda: loop.call_soon_threadsafe(task.cancel))
    wd.on_event = hb.journal_event
    hb.start()
    deadline = clock.now() + wall_s
    poll = max(0.02, min(1.0, float(settings.heartbeat_s) / 2))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll)
            if done:
                break
            if wd.gave_up:                       # task ignored the cancel but the loop is alive
                await mark_run_failed(db, run_id, "stalled", wd.reason)
                raise InvestigationStalled(wd.reason or "")
            if clock.now() >= deadline:          # wall clock: cancel, give cleanup a bounded grace
                task.cancel()
                await asyncio.wait({task}, timeout=float(settings.cleanup_grace_s))
                if not task.done():
                    log.error("run %s ignored cancel for %ss after wall-clock limit; abandoning task",
                              run_id, settings.cleanup_grace_s)
                # Mark failed regardless: a run must never outlive its limit as 'running'.
                await mark_run_failed(db, run_id, "time_limit", f"exceeded {wall_s:.0f}s")
                raise RunTimeLimit(f"exceeded {wall_s:.0f}s", _partial(task))
        if wd.stalled:                           # even if cleanup returned a partial result
            await mark_run_failed(db, run_id, "stalled", wd.reason)
            raise InvestigationStalled(wd.reason or "", _partial(task))
        if task.cancelled():
            if hb.run_gone:
                raise RunReclaimed("run was failed by the sweeper")
            raise asyncio.CancelledError()
        return task.result()
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
        raise
    finally:
        hb.stop()
        if hb.is_alive():
            await asyncio.get_running_loop().run_in_executor(None, hb.join, 5.0)

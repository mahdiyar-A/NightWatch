"""Heartbeat thread: proves the worker process is alive, independent of the event loop.

It runs on its own OS thread with its own blocking connection (`db.sync_connect`), so a wedged
event loop does not silence it - only the watchdog's deliberate give-up (or the process dying)
does. It writes `runs.heartbeat_at` only; no other column is touched. It also drives the
watchdog each tick, which is why the watchdog still works when the loop is blocked.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Callable

from .. import db as dbmod
from .. import metrics
from .watchdog import Watchdog

log = logging.getLogger("nightwatch.liveness")


class HeartbeatThread(threading.Thread):
    def __init__(self, url: str, run_id: int, interval_s: float, *,
                 watchdog: Watchdog | None = None,
                 on_run_gone: Callable[[], None] | None = None):
        super().__init__(name=f"nw-heartbeat-{run_id}", daemon=True)
        self.url, self.run_id = url, run_id
        self.interval_s = max(0.01, float(interval_s))
        self.watchdog = watchdog
        self.on_run_gone = on_run_gone
        self._stop_evt = threading.Event()
        self._conn = None
        self.beats = 0
        self.run_gone = False          # row no longer 'running': someone else (sweeper) reclaimed it
        self.stopped_beating = False   # watchdog gave up: deliberate silence

    def stop(self) -> None:
        self._stop_evt.set()

    def journal_event(self, kind: str, payload: dict) -> None:
        """Best-effort run_events write from this thread (the loop may be unusable)."""
        try:
            conn = self._conn or dbmod.sync_connect(self.url)
            self._conn = conn
            conn.execute("INSERT INTO run_events(run_id, kind, payload) VALUES (%s,%s,%s::jsonb)",
                         (self.run_id, kind, json.dumps(payload, default=str)))
        except Exception:
            log.exception("heartbeat-thread journal write failed")
            self._drop_conn()

    def _drop_conn(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def _beat(self) -> bool:
        """Write one heartbeat. Returns False when the thread should exit."""
        try:
            if self._conn is None:
                self._conn = dbmod.sync_connect(self.url)
            cur = self._conn.execute(
                "UPDATE runs SET heartbeat_at = clock_timestamp() WHERE id = %s AND status = 'running'",
                (self.run_id,))
            if cur.rowcount == 0:
                self.run_gone = True
                if self.on_run_gone:
                    self.on_run_gone()
                return False
            self.beats += 1
        except Exception:
            # A DB blip must not kill the thread: the next tick reconnects. If it lasts longer than
            # sweep_dead_after_s the sweeper will (correctly) treat the worker as dead.
            metrics.inc("heartbeat_write_errors")
            log.warning("heartbeat write failed for run %s", self.run_id, exc_info=True)
            self._drop_conn()
        return True

    def run(self) -> None:
        try:
            while True:
                if self.watchdog is not None:
                    try:
                        self.watchdog.check()          # before the beat, and independent of DB health
                    except Exception:
                        log.exception("watchdog check failed")
                    if self.watchdog.gave_up:
                        self.stopped_beating = True    # on purpose: let the sweeper see a dead worker
                        break
                if not self._beat():
                    break
                if self._stop_evt.wait(self.interval_s):
                    break
        finally:
            self._drop_conn()

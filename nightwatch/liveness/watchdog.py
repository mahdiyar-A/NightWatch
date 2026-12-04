"""Watchdog: turns a stall into a cancel, and a failed cancel into a deliberate silence.

Checked from the heartbeat thread (never the event loop, which is exactly what may be wedged).
  WATCHING   -> stall_reason() set       -> CANCELLING: ask the loop to cancel the investigation task
  CANCELLING -> cancel_grace_s no effect -> GAVE_UP: stop beating on purpose (so the sweeper sees a
                                            dead worker and reclaims the run) and try to interrupt.
Giving up is the fail-safe: a blocking synchronous call cannot be cancelled from inside the
process, so we make the run look dead from outside instead of letting it hold a slot forever.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from .. import metrics
from ..config import Settings
from .clock import Clock, SystemClock
from .tracker import ProgressTracker

log = logging.getLogger("nightwatch.liveness")

WATCHING, CANCELLING, GAVE_UP = "watching", "cancelling", "gave_up"


class Watchdog:
    def __init__(self, tracker: ProgressTracker, settings: Settings, *,
                 cancel: Callable[[], None], is_done: Callable[[], bool],
                 interrupt: Callable[[], None] | None = None,
                 clock: Clock | None = None,
                 on_event: Callable[[str, dict], None] | None = None):
        self._tracker = tracker
        self._cancel_grace_s = float(settings.cancel_grace_s)
        self._cancel = cancel
        self._is_done = is_done
        self._interrupt = interrupt
        self._clock = clock or SystemClock()
        self.on_event = on_event
        self._lock = threading.Lock()
        self._state = WATCHING
        self._cancelled_at = 0.0
        self._reason: str | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def stalled(self) -> bool:
        return self.state != WATCHING

    @property
    def gave_up(self) -> bool:
        return self.state == GAVE_UP

    @property
    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def _emit(self, kind: str, payload: dict) -> None:
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception:
                log.exception("watchdog event hook failed")

    def check(self) -> str:
        """One evaluation step; returns the resulting state. Safe to call from any thread."""
        if self._is_done():
            return self.state
        with self._lock:
            state = self._state
        if state == WATCHING:
            reason = self._tracker.stall_reason()
            if reason is None:
                return WATCHING
            with self._lock:
                self._state, self._reason = CANCELLING, reason
                self._cancelled_at = self._clock.now()
            metrics.inc("liveness_stall_cancels")
            self._emit("liveness.stall_detected", {"reason": reason})
            try:
                self._cancel()      # loop.call_soon_threadsafe(task.cancel)
            except Exception:
                log.exception("could not schedule task cancel (loop closed?)")
            return CANCELLING
        if state == CANCELLING:
            with self._lock:
                overdue = self._clock.now() - self._cancelled_at >= self._cancel_grace_s
                if overdue:
                    self._state = GAVE_UP
            if not overdue:
                return CANCELLING
            metrics.inc("liveness_gave_up")
            self._emit("liveness.gave_up", {"reason": self.reason,
                                            "note": "cancel had no effect; heartbeat stopped so the sweeper reclaims the run"})
            if self._interrupt is not None:
                try:
                    self._interrupt()
                except Exception:
                    log.exception("interrupt hook failed")
            return GAVE_UP
        return state

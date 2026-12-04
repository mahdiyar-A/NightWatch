"""ProgressTracker: the thread-safe ProgressSink that the watchdog reads.

Work code (model streaming, tool start/end) calls `progress()`; a call that enforces its own
time limit wraps itself in `bounded(seconds, label)`. A run is "stalled" only when it is past
EVERY deadline: the idle window AND each active bound. So a legitimately slow, bounded call
(a 10-minute query) is never killed as a stall, but an unbounded silence is.

Everything is accessed under one lock because the event loop writes and the heartbeat thread reads.
"""
from __future__ import annotations

import itertools
import threading
from contextlib import contextmanager
from typing import Iterator

from ..config import Settings
from .clock import Clock, SystemClock


class ProgressTracker:
    def __init__(self, settings: Settings, clock: Clock | None = None):
        self._idle_s = float(settings.stall_idle_s)
        self._grace_s = float(settings.bound_grace_s)
        self._clock = clock or SystemClock()
        self._lock = threading.Lock()
        self._last = self._clock.now()
        self._bounds: dict[int, tuple[float, str]] = {}   # token -> (deadline, label)
        self._tokens = itertools.count(1)

    # --- ProgressSink ---
    def progress(self) -> None:
        with self._lock:
            self._last = self._clock.now()

    @contextmanager
    def bounded(self, seconds: float, label: str) -> Iterator[None]:
        """Stretch the stall deadline to `seconds` + bound_grace_s while the block runs.

        Parallel bounds: each registers its own deadline; the run is stuck only past all of
        them, so the longest bound sets the pace. Entering and leaving count as progress.
        """
        with self._lock:
            now = self._clock.now()
            token = next(self._tokens)
            self._bounds[token] = (now + max(0.0, float(seconds)) + self._grace_s, label)
            self._last = now
        try:
            yield
        finally:
            with self._lock:
                self._bounds.pop(token, None)
                self._last = self._clock.now()

    # --- read side (watchdog) ---
    def stall_reason(self) -> str | None:
        """None while healthy; otherwise a human-readable reason (stored with the stop)."""
        with self._lock:
            now = self._clock.now()
            idle = now - self._last
            if idle < self._idle_s:
                return None
            for deadline, label in self._bounds.values():
                if now < deadline:
                    return None          # a bounded call is still inside its own limit + grace
            if self._bounds:
                late = max(now - d for d, _ in self._bounds.values())
                labels = ", ".join(sorted({lbl for _, lbl in self._bounds.values()}))
                return (f"no progress for {idle:.0f}s; bounded call(s) [{labels}] "
                        f"overran their limit plus grace by {late:.0f}s")
            return f"no progress for {idle:.0f}s (idle window {self._idle_s:.0f}s)"

    def idle_seconds(self) -> float:
        with self._lock:
            return self._clock.now() - self._last

    def active_bounds(self) -> list[str]:
        with self._lock:
            return [lbl for _, lbl in self._bounds.values()]

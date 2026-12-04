"""Progress-reporting interface shared by workers, the tool gateway and the watchdog.

Work code calls `progress()` whenever something observable happens (model chunk, tool
start/end). A call that enforces its own time limit wraps itself in `bounded(seconds, label)`
so the stall deadline stretches to that limit plus grace instead of killing a legitimately
slow call. The real implementation (thread-safe, lock-protected) is `liveness.ProgressTracker`.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Protocol


class ProgressSink(Protocol):
    def progress(self) -> None: ...
    def bounded(self, seconds: float, label: str): ...  # context manager


class NullProgress:
    def progress(self) -> None:
        return None

    @contextmanager
    def bounded(self, seconds: float, label: str) -> Iterator[None]:
        yield

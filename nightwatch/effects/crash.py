"""Crash injection: named points where a test can make the process "die".

`SimulatedCrash` derives from BaseException on purpose: a real process death is not
something `except Exception` handlers get to see, so the executor's own error handling must
not be able to swallow it either. Restart = a fresh executor on the same database.
"""
from __future__ import annotations

from typing import Callable

BEFORE_INTENT = "before_intent"              # nothing written yet
AFTER_INTENT = "after_intent"                # dispatch=started committed, provider not called
AFTER_PROVIDER_CALL = "after_provider_call"  # final step's provider call returned/raised, nothing recorded
AFTER_OUTCOME_WRITE = "after_outcome_write"  # outcome committed


def step_after_call(step: str) -> str:
    """Intermediate step of a multi-step effect: provider call done, step not yet recorded."""
    return f"step:{step}:after_call"


def step_after_record(step: str) -> str:
    """Intermediate step recorded in `effects.step`, next step not started."""
    return f"step:{step}:after_record"


SINGLE_STEP_POINTS = (BEFORE_INTENT, AFTER_INTENT, AFTER_PROVIDER_CALL, AFTER_OUTCOME_WRITE)
PR_POINTS = SINGLE_STEP_POINTS + (
    step_after_call("branch"), step_after_record("branch"),
    step_after_call("commit"), step_after_record("commit"),
)
ALL_POINTS = PR_POINTS   # the 8 named points

CrashHook = Callable[[str], None]


class SimulatedCrash(BaseException):
    """Raised by a crash hook to emulate the worker process dying at a named point."""

    def __init__(self, point: str):
        super().__init__(point)
        self.point = point


class CrashInjector:
    """Crash hook that dies the first `times` times `point` is reached; records what was reached."""

    def __init__(self, point: str | None, times: int = 1):
        self.point = point
        self.remaining = times
        self.reached: list[str] = []
        self.fired = 0

    def __call__(self, point: str) -> None:
        self.reached.append(point)
        if point == self.point and self.remaining > 0:
            self.remaining -= 1
            self.fired += 1
            raise SimulatedCrash(point)


def no_crash(point: str) -> None:
    return None

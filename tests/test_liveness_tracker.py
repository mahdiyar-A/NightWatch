"""ProgressTracker + Watchdog with an injected clock: no real waiting."""
import threading

from nightwatch.config import Settings
from nightwatch.liveness import FakeClock, ProgressTracker, Watchdog
from nightwatch.liveness.watchdog import CANCELLING, GAVE_UP, WATCHING

S = Settings().replace(stall_idle_s=300, bound_grace_s=120, cancel_grace_s=60)


def mk():
    clock = FakeClock()
    return clock, ProgressTracker(S, clock)


def test_idle_stall_after_window_and_progress_resets():
    clock, t = mk()
    clock.advance(299)
    assert t.stall_reason() is None
    t.progress()
    clock.advance(299)
    assert t.stall_reason() is None
    clock.advance(2)
    assert "no progress for 301s" in t.stall_reason()


def test_bounded_call_is_not_killed_as_stall():
    clock, t = mk()
    with t.bounded(600, "tool logs"):
        clock.advance(500)                 # way past the 300s idle window, inside 600s + 120s grace
        assert t.stall_reason() is None
        clock.advance(220)                 # 720s = deadline, not before
        assert t.stall_reason() is not None
        assert "tool logs" in t.stall_reason()
    assert t.active_bounds() == []


def test_parallel_bounds_longest_sets_the_pace():
    clock, t = mk()
    short = t.bounded(100, "short")
    long_ = t.bounded(600, "long")
    short.__enter__(); long_.__enter__()
    clock.advance(400)                     # short's deadline (220) passed, long's (720) has not
    assert t.stall_reason() is None
    clock.advance(330)                     # 730 > 720: past every deadline
    assert t.stall_reason() is not None
    long_.__exit__(None, None, None)       # leaving counts as progress
    assert t.stall_reason() is None
    short.__exit__(None, None, None)


def test_bound_exit_even_on_exception():
    _, t = mk()
    try:
        with t.bounded(10, "x"):
            raise RuntimeError
    except RuntimeError:
        pass
    assert t.active_bounds() == []


def test_tracker_thread_safety():
    _, t = mk()

    def hammer():
        for _ in range(500):
            with t.bounded(5, "x"):
                t.progress()
                t.stall_reason()

    th = [threading.Thread(target=hammer) for _ in range(6)]
    [x.start() for x in th]; [x.join() for x in th]
    assert t.active_bounds() == []


def test_watchdog_cancels_then_gives_up():
    clock, t = mk()
    cancels, interrupts = [], []
    wd = Watchdog(t, S, cancel=lambda: cancels.append(1), is_done=lambda: False,
                  interrupt=lambda: interrupts.append(1), clock=clock)
    assert wd.check() == WATCHING
    clock.advance(301)
    assert wd.check() == CANCELLING and cancels == [1] and wd.stalled
    clock.advance(30)
    assert wd.check() == CANCELLING and not interrupts      # inside cancel grace
    clock.advance(31)
    assert wd.check() == GAVE_UP and wd.gave_up and interrupts == [1]
    wd.check()
    assert cancels == [1] and interrupts == [1]              # each action happens once


def test_watchdog_leaves_bounded_call_alone_and_stops_when_task_done():
    clock, t = mk()
    done = [False]
    wd = Watchdog(t, S, cancel=lambda: None, is_done=lambda: done[0], clock=clock)
    with t.bounded(600, "tool"):
        clock.advance(650)
        assert wd.check() == WATCHING
    clock.advance(1000)
    done[0] = True
    assert wd.check() == WATCHING          # task finished: nothing to cancel

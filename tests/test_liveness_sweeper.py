"""Sweeper: dead heartbeats and over-age runs are failed with stored reasons."""
import asyncio

from nightwatch.config import Settings
from nightwatch.liveness import sweep_once, sweeper_loop
from test_liveness_helpers import inc_row, make_run, run_row

S = Settings().replace(sweep_dead_after_s=180, stale_running_s=10_800, stale_dispatch_s=1800, sweep_interval_s=0.05)


async def test_silent_run_is_failed_interrupted_and_incident_unfinished(db):
    inc, run = await make_run(db, heartbeat_age_s=181)
    res = await sweep_once(db, S)
    assert res.interrupted == [run]
    r, i = await run_row(db, run), await inc_row(db, inc)
    assert (r["status"], r["stop_reason"]) == ("failed", "interrupted") and r["ended_at"] is not None
    assert (i["status"], i["unfinished_reason"]) == ("unfinished", "interrupted")
    assert (await sweep_once(db, S)).total == 0            # idempotent


async def test_healthy_runs_are_left_alone(db):
    _, fresh = await make_run(db, heartbeat_age_s=10)
    _, done = await make_run(db, incident_status="investigated", run_status="completed", heartbeat_age_s=9999)
    assert (await sweep_once(db, S)).total == 0
    assert (await run_row(db, fresh))["status"] == "running"
    assert (await run_row(db, done))["status"] == "completed"


async def test_null_heartbeat_falls_back_to_started_at(db):
    _, young = await make_run(db, heartbeat_age_s=None, started_age_s=5)
    _, old = await make_run(db, heartbeat_age_s=None, started_age_s=500)
    res = await sweep_once(db, S)
    assert res.interrupted == [old] and (await run_row(db, young))["status"] == "running"


async def test_over_age_running_run_fails_with_time_limit_even_if_beating(db):
    inc, run = await make_run(db, heartbeat_age_s=1, started_age_s=10_801)
    res = await sweep_once(db, S)
    assert res.time_limit == [run] and not res.interrupted
    assert (await run_row(db, run))["stop_reason"] == "time_limit"
    assert (await inc_row(db, inc))["unfinished_reason"] == "time_limit"


async def test_dead_and_over_age_is_interrupted_not_time_limit(db):
    _, run = await make_run(db, heartbeat_age_s=500, started_age_s=20_000)
    res = await sweep_once(db, S)
    assert res.interrupted == [run] and not res.time_limit


async def test_incident_stays_in_flight_while_another_run_is_live(db):
    inc, dead = await make_run(db, heartbeat_age_s=500)
    live = await db.fetchval("INSERT INTO runs(incident_id, heartbeat_at) VALUES($1, clock_timestamp()) RETURNING id", inc)
    await sweep_once(db, S)
    assert (await run_row(db, dead))["status"] == "failed" and (await run_row(db, live))["status"] == "running"
    assert (await inc_row(db, inc))["status"] == "running"


async def test_stale_dispatch_without_run_is_parked(db):
    stale = await db.fetchval("INSERT INTO incidents(status, dispatched_at) VALUES('dispatched', clock_timestamp()"
                              " - interval '2 hours') RETURNING id")
    fresh = await db.fetchval("INSERT INTO incidents(status, dispatched_at) VALUES('dispatched', clock_timestamp())"
                              " RETURNING id")
    res = await sweep_once(db, S)
    assert res.stale_dispatch == [stale]
    assert (await inc_row(db, stale))["unfinished_reason"] == "interrupted"
    assert (await inc_row(db, fresh))["status"] == "dispatched"


async def test_concurrent_sweepers_do_not_double_process(db):
    for _ in range(5):
        await make_run(db, heartbeat_age_s=500)
    results = await asyncio.gather(*(sweep_once(db, S) for _ in range(4)))
    swept = [r for res in results for r in res.interrupted]
    assert len(swept) == 5 and len(set(swept)) == 5
    n = await db.fetchval("SELECT count(*) FROM run_events WHERE kind='run.swept'")
    assert n == 5


async def test_sweeper_loop_survives_errors_and_stops(db, monkeypatch):
    import nightwatch.liveness.sweeper as sw
    inc, run = await make_run(db, heartbeat_age_s=500)
    real, calls = sw.sweep_once, []

    async def flaky(d, s):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db blip")
        return await real(d, s)
    monkeypatch.setattr(sw, "sweep_once", flaky)
    stop = asyncio.Event()
    task = asyncio.create_task(sweeper_loop(db, S, stop))
    for _ in range(60):
        await asyncio.sleep(0.05)
        if (await run_row(db, run))["status"] == "failed":
            break
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(calls) >= 2 and (await run_row(db, run))["stop_reason"] == "interrupted"

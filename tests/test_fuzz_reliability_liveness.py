import asyncio
import random

import pytest

from nightwatch.config import Settings
from nightwatch.liveness import ContinuationRefused, request_continuation, sweep_once
from test_liveness_helpers import make_run, inc_row, run_row


@pytest.mark.parametrize('seed', range(25))
async def test_liveness_random_schedule(db, seed):
    rng = random.Random(seed)
    s = Settings().replace(sweep_dead_after_s=180, stale_running_s=10800, max_continuations=3)
    inc, run = await make_run(db)
    terminal = None
    for _ in range(12):
        current = await run_row(db, run)
        if current['status'] == 'running':
            action = rng.choice(['fresh', 'aged', 'complete'])
            if action == 'complete':
                await db.execute("UPDATE runs SET status='completed', ended_at=clock_timestamp() WHERE id=$1 AND status='running'", run)
                await db.execute("UPDATE incidents SET status='investigated' WHERE id=$1", inc)
            else:
                age = 0 if action == 'fresh' else 500
                await db.execute("UPDATE runs SET heartbeat_at=clock_timestamp()-make_interval(secs=>$2::float8) WHERE id=$1", run, float(age))
                await asyncio.gather(sweep_once(db, s), sweep_once(db, s))
                if action == 'fresh':
                    assert (await run_row(db, run))['status'] == 'running', f'seed={seed} fresh heartbeat swept'
        else:
            await sweep_once(db, s)
        row = await run_row(db, run)
        if row['status'] in ('completed', 'failed'):
            assert terminal in (None, row['status']), f'seed={seed} terminal changed {terminal} -> {row["status"]}'
            terminal = row['status']
        active = await db.fetchval("SELECT EXISTS(SELECT 1 FROM runs WHERE incident_id=$1 AND status='running')", inc)
        assert not active or (await inc_row(db, inc))['status'] != 'unfinished', f'seed={seed} active incident swept'

    ci, _ = await make_run(db, incident_status='unfinished', run_status='failed')
    await db.execute("UPDATE incidents SET unfinished_reason='interrupted' WHERE id=$1", ci)
    starts = []
    async def start(req):
        starts.append(req.continuation_no)
        await asyncio.sleep(rng.random() / 1000)
    for _ in range(4):
        results = await asyncio.gather(*(request_continuation(db, ci, s, start) for _ in range(rng.randint(2, 5))), return_exceptions=True)
        assert all(not isinstance(x, BaseException) or isinstance(x, ContinuationRefused) for x in results), f'seed={seed} {results}'
        row = await inc_row(db, ci)
        assert row['continuation_count'] <= 3 and len(starts) <= 3, f'seed={seed} count={row["continuation_count"]} starts={starts}'
        await db.execute("UPDATE incidents SET status='unfinished' WHERE id=$1", ci)

@pytest.mark.parametrize('seed', range(5))
async def test_heartbeat_start_stop_schedule(db, database_url, seed):
    from nightwatch.liveness.heartbeat import HeartbeatThread

    rng = random.Random(seed)
    s = Settings().replace(sweep_dead_after_s=180, stale_running_s=10800)
    inc, run = await make_run(db)
    for _ in range(rng.randint(1, 3)):
        heartbeat = HeartbeatThread(database_url, run, 0.02)
        heartbeat.start()
        try:
            for _ in range(100):
                if heartbeat.beats:
                    break
                await asyncio.sleep(0.01)
            assert heartbeat.beats, f'seed={seed} heartbeat did not start'
            await sweep_once(db, s)
            assert (await run_row(db, run))['status'] == 'running', f'seed={seed} fresh heartbeat swept'
            assert (await inc_row(db, inc))['status'] != 'unfinished', f'seed={seed} active incident swept'
        finally:
            heartbeat.stop()
            await asyncio.to_thread(heartbeat.join, 2)
        assert not heartbeat.is_alive(), f'seed={seed} heartbeat did not stop'

import asyncio
import random

import pytest

from nightwatch.admission import drain_once
from nightwatch.config import Settings
from nightwatch.intake import ingest_alert


@pytest.mark.parametrize('seed', range(25))
async def test_admission_random_interleavings(db, seed):
    rng = random.Random(seed)
    limit = rng.randint(1, 6)
    s = Settings(corr_mode='off', max_concurrent=limit, max_per_window=rng.randint(2, 12),
                 max_per_hour=100, window_seconds=300, redispatch_guard_s=120)
    attempts = {}
    started = []

    async def observe():
        n = await db.fetchval("SELECT count(*) FROM incidents WHERE status IN ('dispatched','running')")
        assert n <= limit, f'seed={seed} in-flight={n} limit={limit}'

    async def start(incident, request):
        await observe()
        attempts[incident] = attempts.get(incident, 0) + 1
        if incident % 5 == 0 and attempts[incident] < 3:
            raise RuntimeError('scheduled start failure')
        if incident % 7 == 0 and attempts[incident] == 1:
            await asyncio.sleep(0.002)
            raise RuntimeError('scheduled start timeout')
        started.append(incident)

    async def ingest(n):
        await asyncio.sleep(rng.random() / 500)
        result = await ingest_alert(db, s, 'fuzz', {'id': str(n), 'title': f'event {n}',
            'service': f'svc-{n}', 'severity': rng.choice(['critical', 'low', 'high'])}, start_run=start)
        await observe()
        return result

    await asyncio.gather(*(ingest(n) for n in range(12)))
    for _ in range(4):
        await drain_once(db, s, start_run=start)
        await observe()
        await db.execute("UPDATE incidents SET status='investigated' WHERE status='dispatched'")
    await db.execute("UPDATE incidents SET opened_at=clock_timestamp()-interval '1 hour' WHERE status='new'")
    await drain_once(db, s, start_run=start)
    await observe()
    await db.execute("UPDATE incidents SET status='investigated' WHERE status='dispatched'")
    rows = await db.fetch('SELECT status, queue_reason, unfinished_reason FROM incidents')
    for row in rows:
        assert row['status'] in ('investigated', 'queued', 'merged', 'abandoned', 'unfinished'), f'seed={seed} {dict(row)}'
        if row['status'] in ('queued', 'abandoned'):
            assert row['queue_reason'], f'seed={seed} {dict(row)}'
        if row['status'] == 'unfinished':
            assert row['unfinished_reason'], f'seed={seed} {dict(row)}'


@pytest.mark.parametrize('seed', range(25))
async def test_queued_critical_precedes_lower_severity(db, seed):
    rng = random.Random(seed)
    s = Settings(max_concurrent=rng.randint(1, 6), max_per_window=100, max_per_hour=100)
    severities = ['critical', 'low', 'high', 'critical', 'info']
    rng.shuffle(severities)
    for severity in severities:
        await db.execute("INSERT INTO incidents(org,status,severity,title,queue_reason,queued_at,queued_request) "
                         "VALUES('priority','queued',$1,'test','waiting_turn',clock_timestamp(),'{}'::jsonb)", severity)
    order = []
    async def start(incident, request):
        order.append(await db.fetchval('SELECT severity FROM incidents WHERE id=$1', incident))
        await db.execute("UPDATE incidents SET status='investigated' WHERE id=$1", incident)
    await drain_once(db, s, org='priority', start_run=start)
    assert order[:2] == ['critical', 'critical'], f'seed={seed} order={order}'

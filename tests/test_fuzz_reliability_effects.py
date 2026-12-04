import asyncio
import random

import pytest

from nightwatch.effects import PR_POINTS, SINGLE_STEP_POINTS, CrashInjector, SimulatedCrash
from nightwatch.effects.fakes import MODES, FakeIssues, FakeRepo, FakeSlack, FaultPlan
from test_t7_crash_matrix import _executor, _spec


@pytest.mark.parametrize('kind', ['slack', 'ticket_comment', 'pull_request'])
@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('seed', range(5))
async def test_random_crash_and_competing_workers(db, kind, mode, seed):
    rng = random.Random(seed)
    plan = FaultPlan(mode, ops=frozenset({rng.choice(['create_branch', 'put_file', 'create_pull'])}) if kind == 'pull_request' else None)
    service = {'slack': FakeSlack, 'ticket_comment': FakeIssues, 'pull_request': FakeRepo}[kind](plan)
    target, payload = _spec(kind)
    initial = _executor(db, kind, service)
    row = await initial.create_effect(101, kind, target, payload)
    did = row.delivery_id
    await initial.authorize(did, by='oncall')
    writes = []
    methods = {'slack': ['post_message'], 'ticket_comment': ['create_comment'],
               'pull_request': ['create_branch', 'put_file', 'create_pull']}[kind]
    for name in methods:
        original = getattr(service, name)
        async def audited(*args, _original=original, _name=name, **kwargs):
            outcome = (await initial.get(did)).outcome
            writes.append((_name, outcome))
            return await _original(*args, **kwargs)
        setattr(service, name, audited)

    points = PR_POINTS if kind == 'pull_request' else SINGLE_STEP_POINTS
    schedule = [rng.choice(points) for _ in range(rng.randint(1, 3))]
    for point in schedule:
        ex = _executor(db, kind, service, CrashInjector(point))
        try:
            await ex.recover_in_flight()
            if rng.choice([True, False]):
                await ex.dispatch_effect(did)
            else:
                await ex.run_pending()
        except SimulatedCrash:
            pass

    # Workers are live during these races; recovery only declares an attempt dead after restart.
    a, b = _executor(db, kind, service), _executor(db, kind, service)
    a.inflight_stale_s = b.inflight_stale_s = 120
    for _ in range(3):
        calls = [a.dispatch_effect, b.reconcile_effect, b.dispatch_effect, a.reconcile_effect]
        rng.shuffle(calls)
        await asyncio.gather(*(call(did) for call in calls))
    for _ in range(10):
        restart = _executor(db, kind, service)
        await restart.recover_in_flight()
        await restart.run_pending()
        row = await restart.get(did)
        if row.is_final:
            break
    context = f'seed={seed} kind={kind} mode={mode} schedule={schedule} writes={writes}'
    assert all(outcome != 'unknown' for _, outcome in writes), context
    assert row.outcome == 'succeeded', f'{context} outcome={row.outcome}'
    if kind == 'pull_request':
        assert service.counts() == {'branches': 1, 'commits': 2, 'pulls': 1}, f'{context} counts={service.counts()}'
    else:
        assert service.count() == 1, f'{context} count={service.count()}'

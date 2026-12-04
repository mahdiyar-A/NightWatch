"""T1: intake without loss: dedupe, budgets, durable queue, ordering, bounded drain, failing starts."""
from __future__ import annotations

import asyncio
import random
from collections import Counter

import pytest

from nightwatch.admission import admit_or_queue, drain_loop, drain_once
from nightwatch.config import Settings
from nightwatch.intake import fingerprint, ingest_alert, normalize
from nightwatch.models import REASON_TEXT, severity_rank
from test_t1_support import _p12_db, db  # noqa: F401  (private database, see module docstring)


def S(**kw) -> Settings:
    base = dict(corr_mode="off", max_concurrent=6, max_per_window=10_000, max_per_hour=10_000,
                window_seconds=300, max_dispatches_per_pass=100, redispatch_guard_s=120)
    base.update(kw)
    return Settings(**base)


class FakeRuns:
    """Stands in for the orchestrator: records starts, tracks slots, can fail on demand."""

    def __init__(self, db, fail=lambda req: False):
        self.db, self.fail = db, fail
        self.started: list[int] = []
        self.active: set[int] = set()
        self.max_active = 0
        self.attempts: Counter = Counter()

    async def start_run(self, incident_id, request):
        self.attempts[incident_id] += 1
        if self.fail(request):
            raise RuntimeError("provider down\nsecret-ish detail " + "x" * 600)
        self.started.append(incident_id)
        self.active.add(incident_id)
        self.max_active = max(self.max_active, len(self.active))

    async def finish_all(self):
        ids = list(self.active)
        if ids:
            await self.db.execute("UPDATE incidents SET status='investigated' WHERE id=ANY($1)", ids)
        self.active.clear()


def al(n, service=None, title=None, severity="medium", **extra):
    return {"id": f"a{n}", "title": title or f"unique problem number {n} in subsystem q{n}",
            "service": service or f"svc-{n:03d}", "severity": severity, **extra}


async def incident(db, org="default"):
    return await db.fetchrow("SELECT * FROM incidents ORDER BY id DESC LIMIT 1")


async def mk_queued(db, severity, *, attempts=0, age_s=0, org="default"):
    return await db.fetchval(
        """INSERT INTO incidents(org, status, severity, title, queue_reason, queued_at, start_attempts, queued_request)
           VALUES($1,'queued',$2,'t','waiting_turn', clock_timestamp() - make_interval(secs=>$3::float8), $4, '{}'::jsonb)
           RETURNING id""", org, severity, float(age_s), attempts)


# ---------------------------------------------------------------- normalize / fingerprint

def test_normalize_maps_common_shapes_and_never_raises():
    n = normalize("PagerDuty", {"id": "Q1", "summary": "  Disk   FULL ", "labels": {"service": "Billing-API"},
                                "severity": "P1"})
    assert (n.source, n.source_alert_id, n.title, n.service, n.severity) == (
        "pagerduty", "Q1", "Disk   FULL", "billing-api", "critical")
    for junk in (None, "plain text", 42, [1, 2], {}, {"title": {"nested": 1}}):
        got = normalize("x", junk)
        assert got.title and got.source_alert_id
    same = normalize("x", {"title": "t"}).source_alert_id
    assert same == normalize("x", {"title": "t"}).source_alert_id          # derived id is stable
    assert same != normalize("x", {"title": "u"}).source_alert_id


def test_fingerprint_normalizes_title_and_service():
    a = fingerprint("s", "1", "Disk  Full", "Billing")
    assert a == fingerprint("s", "1", " disk full ", "billing")
    assert a != fingerprint("s", "2", "disk full", "billing")
    assert a != fingerprint("s", "1", "disk full", "other")
    assert a != fingerprint("t", "1", "disk full", "billing")


# ---------------------------------------------------------------- intake

async def test_duplicate_is_acknowledged_and_does_nothing_more(db):
    runs = FakeRuns(db)
    s = S()
    first = await ingest_alert(db, s, "prom", al(1), start_run=runs.start_run)
    again = await ingest_alert(db, s, "prom", al(1), start_run=runs.start_run)
    assert not first.duplicate and again.duplicate
    assert again.incident_id == first.incident_id and again.admission is None
    assert await db.fetchval("SELECT count(*) FROM alerts") == 1
    assert await db.fetchval("SELECT count(*) FROM incidents") == 1
    assert runs.attempts[first.incident_id] == 1


async def test_garbage_payload_is_stored_not_lost(db):
    runs = FakeRuns(db)
    res = await ingest_alert(db, S(), "weird", "just a string", start_run=runs.start_run)
    assert res.alert_id and res.incident_id
    assert (await db.fetchval("SELECT payload FROM alerts WHERE id=$1", res.alert_id)) == {"raw": "just a string"}


# ---------------------------------------------------------------- budgets and reasons

async def test_concurrency_budget_queues_then_drain_starts(db):
    runs, s = FakeRuns(db), S(max_concurrent=2)
    results = [await ingest_alert(db, s, "p", al(i), start_run=runs.start_run) for i in range(3)]
    assert [r.admission.decision for r in results] == ["dispatched", "dispatched", "queued"]
    assert results[2].admission.reason == "concurrency"
    assert results[2].admission.reason_text == REASON_TEXT["concurrency"]
    row = await db.fetchrow("SELECT status, queue_reason, queued_request FROM incidents WHERE id=$1", results[2].incident_id)
    assert (row["status"], row["queue_reason"]) == ("queued", "concurrency")
    assert row["queued_request"]["incident_id"] == results[2].incident_id        # stored request is complete
    assert (await drain_once(db, s, start_run=runs.start_run)).started == []
    await runs.finish_all()
    assert (await drain_once(db, s, start_run=runs.start_run)).started == [results[2].incident_id]


async def test_hourly_budget(db):
    runs, s = FakeRuns(db), S(max_per_hour=2)
    out = []
    for i in range(3):
        out.append(await ingest_alert(db, s, "p", al(i), start_run=runs.start_run))
        await runs.finish_all()                       # slots are free; only the hourly budget binds
    assert [r.admission.decision for r in out] == ["dispatched", "dispatched", "queued"]
    assert out[2].admission.reason == "hourly_limit"


async def test_window_budget_frees_after_window(db):
    runs, s = FakeRuns(db), S(max_per_window=2, window_seconds=1)
    out = []
    for i in range(3):
        out.append(await ingest_alert(db, s, "p", al(i), start_run=runs.start_run))
        await runs.finish_all()
    assert out[2].admission.reason == "rate_limited"
    assert (await drain_once(db, s, start_run=runs.start_run)).blocked_reason == "rate_limited"
    await asyncio.sleep(1.3)
    assert (await drain_once(db, s, start_run=runs.start_run)).started == [out[2].incident_id]


async def test_waiting_turn_when_others_are_queued_even_if_budget_is_free(db):
    runs, s = FakeRuns(db), S(max_concurrent=1)
    a = await ingest_alert(db, s, "p", al(1), start_run=runs.start_run)
    b = await ingest_alert(db, s, "p", al(2), start_run=runs.start_run)       # queued: concurrency
    await runs.finish_all()
    c = await ingest_alert(db, s, "p", al(3), start_run=runs.start_run)       # budget free, but b is waiting
    assert (c.admission.decision, c.admission.reason) == ("queued", "waiting_turn")
    assert runs.attempts[c.incident_id] == 0
    await drain_once(db, s, start_run=runs.start_run)
    assert runs.started == [a.incident_id, b.incident_id]                     # b first (older), c waits for a slot
    await runs.finish_all()
    await drain_once(db, s, start_run=runs.start_run)
    assert runs.started[-1] == c.incident_id


async def test_stale_dispatch_and_stale_running_do_not_count(db):
    s = S(max_concurrent=1, stale_dispatch_s=60, stale_running_s=600)
    await db.execute("""INSERT INTO incidents(status, dispatched_at) VALUES
        ('dispatched', clock_timestamp() - interval '2 hours'),
        ('running',    clock_timestamp() - interval '3 hours')""")
    runs = FakeRuns(db)
    res = await ingest_alert(db, s, "p", al(1), start_run=runs.start_run)
    assert res.admission.decision == "dispatched" and res.admission.started
    # and a FRESH in-flight one does count
    res2 = await ingest_alert(db, s, "p", al(2), start_run=runs.start_run)
    assert res2.admission.reason == "concurrency"


async def test_blocked_drain_stamps_reason_on_every_waiting_row(db):
    s = S(max_concurrent=1)
    await db.execute("INSERT INTO incidents(status, dispatched_at) VALUES ('dispatched', clock_timestamp())")
    ids = [await mk_queued(db, "low") for _ in range(3)]
    res = await drain_once(db, s, start_run=FakeRuns(db).start_run)
    assert res.blocked_reason == "concurrency" and res.started == []
    rows = await db.fetch("SELECT queue_reason FROM incidents WHERE id=ANY($1)", ids)
    assert {r["queue_reason"] for r in rows} == {"concurrency"}


# ---------------------------------------------------------------- queue behaviour

async def test_alert_merged_into_queued_incident_refreshes_stored_request(db):
    runs, s = FakeRuns(db), S(corr_mode="live", max_concurrent=1)
    await ingest_alert(db, s, "p", al(1), start_run=runs.start_run)                       # takes the only slot
    b = await ingest_alert(db, s, "p", al(2, service="svc-b", title="checkout latency high"), start_run=runs.start_run)
    b2 = await ingest_alert(db, s, "p", {"id": "b2", "title": "checkout latency very high", "service": "svc-b",
                                         "severity": "critical"}, start_run=runs.start_run)
    assert b2.merged and b2.incident_id == b.incident_id
    assert b2.admission.decision == "queued"
    row = await db.fetchrow("SELECT severity, alert_count, queued_request FROM incidents WHERE id=$1", b.incident_id)
    assert row["alert_count"] == 2 and row["severity"] == "critical"          # severity only escalates
    assert row["queued_request"]["alert_count"] == 2 and row["queued_request"]["severity"] == "critical"
    assert "very high" in row["queued_request"]["brief"]


async def test_already_dispatched_incident_is_not_started_twice(db):
    runs, s = FakeRuns(db), S(corr_mode="live")
    a = await ingest_alert(db, s, "p", al(1, title="api errors rising"), start_run=runs.start_run)
    a2 = await ingest_alert(db, s, "p", {"id": "x2", "title": "api errors rising fast", "service": a and "svc-001"},
                            start_run=runs.start_run)
    assert a2.merged and a2.admission.decision == "dispatched" and not a2.admission.started
    assert runs.attempts[a.incident_id] == 1
    direct = await admit_or_queue(db, s, a.incident_id, None, start_run=runs.start_run)
    assert direct.decision == "dispatched" and runs.attempts[a.incident_id] == 1


async def test_investigated_incident_is_not_restarted_by_new_alerts(db):
    runs, s = FakeRuns(db), S(corr_mode="live")
    a = await ingest_alert(db, s, "p", al(1, title="api errors rising"), start_run=runs.start_run)
    await runs.finish_all()
    a2 = await ingest_alert(db, s, "p", {"id": "x2", "title": "api errors rising again", "service": "svc-001"},
                            start_run=runs.start_run)
    assert a2.merged and a2.admission.decision == "noop"
    assert runs.attempts[a.incident_id] == 1


async def test_drain_order_retrying_last_then_severity_unknown_last_oldest_first(db):
    low_old = await mk_queued(db, "low", age_s=50)
    crit_new = await mk_queued(db, "critical", age_s=1)
    crit_old = await mk_queued(db, "critical", age_s=40)
    unknown = await mk_queued(db, None, age_s=90)
    info = await mk_queued(db, "info", age_s=80)
    high = await mk_queued(db, "high", age_s=30)
    retry_crit = await mk_queued(db, "critical", attempts=1, age_s=100)
    runs = FakeRuns(db)
    await drain_once(db, S(max_concurrent=50), start_run=runs.start_run)
    assert runs.started == [crit_old, crit_new, high, low_old, info, unknown, retry_crit]


async def test_drain_pass_is_bounded_by_dispatch_cap(db):
    ids = [await mk_queued(db, "low", age_s=10 - i) for i in range(5)]
    runs, s = FakeRuns(db), S(max_dispatches_per_pass=2, max_concurrent=50)
    assert len((await drain_once(db, s, start_run=runs.start_run)).started) == 2
    assert len((await drain_once(db, s, start_run=runs.start_run)).started) == 2
    assert len((await drain_once(db, s, start_run=runs.start_run)).started) == 1
    assert runs.started == ids


async def test_drain_pass_is_bounded_by_failure_cap_and_skips_failures(db):
    bad = [await mk_queued(db, "critical", age_s=20 - i) for i in range(5)]
    good = await mk_queued(db, "low", age_s=1)
    runs = FakeRuns(db, fail=lambda req: False)
    runs.fail = lambda req: False
    failing = set(bad)

    async def start(iid, req):
        if iid in failing:
            runs.attempts[iid] += 1
            raise RuntimeError("nope")
        await runs.start_run(iid, req)

    s = S(max_failed_per_pass=2, max_concurrent=50)
    res = await drain_once(db, s, start_run=start)
    assert len(res.failed) == 2 and res.started == []        # stopped after 2 failures, did not loop on them
    s2 = S(max_failed_per_pass=25, max_concurrent=50)
    res = await drain_once(db, s2, start_run=start)
    assert good in res.started                               # failing incidents did not block the healthy one
    assert len(set(res.failed)) == len(res.failed)           # each failing incident tried once per pass


async def test_orphaned_new_incident_is_rescued_by_drain(db):
    iid = await db.fetchval("INSERT INTO incidents(status, title, severity, opened_at) "
                            "VALUES ('new','orphan','high', clock_timestamp() - interval '10 minutes') RETURNING id")
    fresh = await db.fetchval("INSERT INTO incidents(status, title) VALUES ('new','fresh') RETURNING id")
    runs = FakeRuns(db)
    res = await drain_once(db, S(), start_run=runs.start_run)
    assert res.started == [iid]
    assert (await db.fetchval("SELECT status FROM incidents WHERE id=$1", fresh)) == "new"   # still inside the guard


async def test_drain_loop_runs_until_stopped(db):
    iid = await mk_queued(db, "high")
    runs = FakeRuns(db)
    stop = asyncio.Event()
    task = asyncio.create_task(drain_loop(db, S(), start_run=runs.start_run, stop=stop, interval_s=0.05))
    await asyncio.sleep(0.3)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert runs.started == [iid]


# ---------------------------------------------------------------- failing starts

async def test_failed_start_releases_reservation_and_abandons_after_max_attempts(db):
    runs = FakeRuns(db, fail=lambda req: "svc-bad" in req["services"])
    s = S(max_start_attempts=3, max_concurrent=2)
    bad = await ingest_alert(db, s, "p", al(1, service="svc-bad"), start_run=runs.start_run)
    row = await db.fetchrow("SELECT status, start_attempts, dispatched_at, queue_reason FROM incidents WHERE id=$1", bad.incident_id)
    assert (row["status"], row["start_attempts"], row["queue_reason"]) == ("queued", 1, "dispatch_failed")
    assert row["dispatched_at"] is None                                       # reservation released
    ok = await ingest_alert(db, s, "p", al(2), start_run=runs.start_run)      # not blocked by the failing one
    assert ok.admission.decision == "queued" and ok.admission.reason == "waiting_turn"
    for _ in range(3):
        await drain_once(db, s, start_run=runs.start_run)
    bad_row = await db.fetchrow("SELECT status, start_attempts, queue_reason, summary, unfinished_reason FROM incidents WHERE id=$1", bad.incident_id)
    assert bad_row["status"] == "abandoned" and bad_row["start_attempts"] == 3
    assert bad_row["queue_reason"] == "dispatch_failed" and "3 failed start attempts" in bad_row["summary"]
    assert "\n" not in bad_row["summary"] and len(bad_row["summary"]) < 450      # one line, truncated
    assert (await db.fetchval("SELECT status FROM incidents WHERE id=$1", ok.incident_id)) == "dispatched"
    assert runs.attempts[bad.incident_id] == 3                                # never tried a 4th time


async def test_cancelled_start_gives_the_slot_back_without_counting_an_attempt(db):
    s = S()
    a = await ingest_alert(db, s, "p", al(1), start_run=FakeRuns(db).start_run)
    await db.execute("UPDATE incidents SET status='new', dispatched_at=NULL WHERE id=$1", a.incident_id)
    started = asyncio.Event()

    async def hang(iid, req):
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(admit_or_queue(db, s, a.incident_id, None, start_run=hang))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await db.fetchrow("SELECT status, start_attempts, queue_reason FROM incidents WHERE id=$1", a.incident_id)
    assert (row["status"], row["start_attempts"], row["queue_reason"]) == ("queued", 0, "dispatch_failed")


# ---------------------------------------------------------------- the flood

async def test_t1_flood_200_alerts_30_duplicates_50_correlated(db):
    """200 alerts at once: 120 distinct incidents, 30 duplicates ignored, 50 folded into existing
    incidents; never more than max_concurrent runs; most severe start first; one always-failing
    start is abandoned after 3 attempts without blocking anyone."""
    rnd = random.Random(1234)
    s = S(corr_mode="live", max_concurrent=6)
    sev = ["critical", "high", "medium", "low", "info", None]
    bad_service = "svc-007"
    runs = FakeRuns(db, fail=lambda req: bad_service in req["services"])

    base = [al(i, severity=sev[i % len(sev)]) for i in range(120)]
    dupes = [dict(a) for a in rnd.sample(base, 30)]
    correlated = [{"id": f"c{j}", "title": f"degraded latency after deploy wave {j}",
                   "service": f"svc-{(j % 10) * 11 + 1:03d}", "severity": "medium"} for j in range(50)]
    flood = [("prom", a) for a in base] + [("prom", d) for d in dupes] + [("prom", c) for c in correlated]
    assert len(flood) == 200
    rnd.shuffle(flood)

    results = await asyncio.gather(*[ingest_alert(db, s, src, a, start_run=runs.start_run) for src, a in flood])

    # --- nothing lost, duplicates ignored, correlation folded
    assert sum(r.duplicate for r in results) == 30
    assert sum(r.merged for r in results) == 50
    assert await db.fetchval("SELECT count(*) FROM alerts") == 170
    assert await db.fetchval("SELECT count(*) FROM incidents") == 120
    assert await db.fetchval("SELECT sum(alert_count) FROM incidents") == 170
    assert await db.fetchval("SELECT count(*) FROM alerts WHERE incident_id IS NULL") == 0
    assert runs.max_active <= s.max_concurrent
    # while the flood lasts only the budget's worth is running; the rest wait WITH a reason
    states = Counter(r["status"] for r in await db.fetch("SELECT status FROM incidents"))
    assert states["dispatched"] <= 6 and states["queued"] >= 100
    assert await db.fetchval("SELECT count(*) FROM incidents WHERE status='queued' AND queue_reason IS NULL") == 0

    # --- drain to completion: runs finish, freeing slots, queue empties in priority order
    first_wave = len(runs.started)
    for _ in range(200):
        await runs.finish_all()
        res = await drain_once(db, s, start_run=runs.start_run)
        in_flight = await db.fetchval("SELECT count(*) FROM incidents WHERE status IN ('dispatched','running')")
        assert in_flight <= s.max_concurrent and runs.max_active <= s.max_concurrent
        if not res.started and not await db.fetchval("SELECT count(*) FROM incidents WHERE status='queued'"):
            break
    await runs.finish_all()

    # --- every incident ends terminal; abandoned ones carry a reason
    rows = await db.fetch("SELECT id, status, queue_reason, summary, service, severity, queued_at FROM incidents")
    assert {r["status"] for r in rows} <= {"investigated", "abandoned"}
    abandoned = [r for r in rows if r["status"] == "abandoned"]
    assert [r["service"] for r in abandoned] == [bad_service]
    assert abandoned[0]["queue_reason"] == "dispatch_failed" and abandoned[0]["summary"]
    assert runs.attempts[abandoned[0]["id"]] == s.max_start_attempts
    assert sum(1 for r in rows if r["status"] == "investigated") == 119

    # --- priority: everything that started from the queue came out most-severe first
    by_id = {r["id"]: r for r in rows}
    drained = [i for i in runs.started[first_wave:]]
    key = lambda i: (severity_rank(by_id[i]["severity"]), by_id[i]["queued_at"], i)  # noqa: E731
    assert drained == sorted(drained, key=key)
    crit_pos = [n for n, i in enumerate(drained) if by_id[i]["severity"] == "critical"]
    low_pos = [n for n, i in enumerate(drained) if by_id[i]["severity"] == "low"]
    assert crit_pos and low_pos and max(crit_pos) < min(low_pos)

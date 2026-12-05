"""Regressions for defects found by independent review."""

from nightwatch.effects import EffectExecutor, SlackEffects


class WebhookLikeSlack:
    """Accepts a post but cannot confirm delivery (no message id) and cannot be searched."""
    async def post_message(self, channel, text, metadata, blocks=None):
        return {}

    async def history(self, channel, oldest):
        return [], True


async def test_unconfirmed_receipt_is_not_reported_as_success(db):
    ex = EffectExecutor(db, [SlackEffects(WebhookLikeSlack())])
    e = await ex.create_effect(1, "slack", {"channel": "c"}, {"channel": "c", "text": "t"}, incident_id=1, stable_target="x")
    await ex.authorize(e.delivery_id, "t")
    row = await ex.dispatch_effect(e.delivery_id)
    assert row.outcome == "accepted" and row.step is None
    row = await ex.reconcile_effect(e.delivery_id)
    assert row.outcome != "succeeded"            # nothing verified the delivery, so success may not be claimed


async def test_same_alert_in_two_orgs_is_not_a_duplicate(db):
    from nightwatch.config import Settings
    from nightwatch.intake import ingest_alert

    async def noop(incident_id, request):
        return 1
    raw = {"source_alert_id": "a1", "title": "disk full", "service": "db"}
    first = await ingest_alert(db, Settings(), "x", raw, start_run=noop, org="org-a")
    second = await ingest_alert(db, Settings(), "x", raw, start_run=noop, org="org-b")
    assert not second.duplicate and second.incident_id != first.incident_id


def test_recurring_alertmanager_firing_gets_a_new_identity():
    from nightwatch.intake.webhooks import explode
    mk = lambda starts: {"alerts": [{"status": "firing", "labels": {"alertname": "A", "service": "s"}, "fingerprint": "f", "startsAt": starts}]}  # noqa: E731
    a, b, again = (explode("am", mk(s))[0]["source_alert_id"] for s in ("T1", "T2", "T1"))
    assert a != b and a == again          # new outage = new id; repeat notification of the same firing = same id


async def test_crash_between_reserve_and_start_is_reclaimed_then_abandoned(db):
    from nightwatch.admission import drain_once
    from nightwatch.config import Settings
    s = Settings(redispatch_guard_s=1, max_start_attempts=2)
    inc = await db.fetchval("INSERT INTO incidents(status, severity, dispatched_at, queued_request) "
                            "VALUES('dispatched','high', clock_timestamp() - interval '10 seconds', '{}') RETURNING id")
    started = []

    async def start(incident_id, request):
        started.append(incident_id)
        raise RuntimeError("process died again")      # a crash-looping start

    await drain_once(db, s, start_run=start)
    row = await db.fetchrow("SELECT status, start_attempts FROM incidents WHERE id=$1", inc)
    assert started == [inc]                              # the stalled reservation was picked up and re-started
    assert row["status"] in ("queued", "abandoned") and row["start_attempts"] >= 1
    for _ in range(3):
        await db.execute("UPDATE incidents SET dispatched_at=clock_timestamp()-interval '10 seconds' "
                         "WHERE id=$1 AND status='dispatched'", inc)
        await drain_once(db, s, start_run=start)
    assert (await db.fetchval("SELECT status FROM incidents WHERE id=$1", inc)) == "abandoned"   # bounded retries


async def test_effects_lost_to_a_crash_after_commit_are_backfilled(db, fixtures_dir):
    from nightwatch.config import Settings
    from nightwatch.orchestrator import NightWatch
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off"))
    res = await nw.ingest("test", {"source_alert_id": "ob", "title": "outage", "service": "s", "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    assert await db.fetchval("SELECT count(*) FROM effects WHERE incident_id=$1", res.incident_id) == 2
    await db.execute("DELETE FROM effects WHERE incident_id=$1", res.incident_id)    # as if the process died before creating them
    await nw._backfill_effects()
    assert await db.fetchval("SELECT count(*) FROM effects WHERE incident_id=$1", res.incident_id) == 2
    await nw._backfill_effects()                                                        # idempotent
    assert await db.fetchval("SELECT count(*) FROM effects WHERE incident_id=$1", res.incident_id) == 2


async def test_human_resolution_clears_the_needs_human_flag(db):
    ex = EffectExecutor(db, [SlackEffects(WebhookLikeSlack())])
    e = await ex.create_effect(7, "slack", {"channel": "c"}, {"channel": "c", "text": "t"}, incident_id=7, stable_target="nh")
    await ex.authorize(e.delivery_id, "t")
    await db.execute("UPDATE effects SET outcome='unknown', dispatch='started', evidence=$2 WHERE delivery_id=$1",
                     e.delivery_id, {"needs_human": True})
    row = await ex.resolve(e.delivery_id, True, "checked Slack by hand: it landed")
    assert row.outcome == "succeeded"
    assert (await db.fetchval("SELECT evidence->>'needs_human' FROM effects WHERE delivery_id=$1", e.delivery_id)) == "false"

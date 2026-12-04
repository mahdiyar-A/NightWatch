"""Effect intent is durable with the report and backfilled per missing kind (review F4, F7, F9) and model text is
neutralised before it reaches Slack or a ticket (F5)."""
import json

from nightwatch.config import Settings
from nightwatch.effects.neutralize import slack_text, ticket_markdown
from nightwatch.orchestrator import NightWatch


def _settings(fixtures_dir):
    return Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off")


async def _kinds(db, incident_id):
    return sorted(r["kind"] for r in await db.fetch("SELECT kind FROM effects WHERE incident_id=$1", incident_id))


async def test_crash_between_effects_is_backfilled_per_kind(db, fixtures_dir):
    nw = NightWatch(db, _settings(fixtures_dir))
    real_create = nw.effects.create_effect
    calls = {"n": 0}

    async def crash_on_second(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("worker died between effects")
        return await real_create(*a, **k)
    nw.effects.create_effect = crash_on_second
    res = await nw.ingest("test", {"source_alert_id": "lost-2", "title": "outage", "service": "svc",
                                   "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    row = await db.fetchrow("SELECT status, effect_kinds, report_run_id FROM incidents WHERE id=$1", res.incident_id)
    assert row["status"] == "investigated" and row["effect_kinds"] == ["slack", "ticket_comment"]
    assert await _kinds(db, res.incident_id) == ["slack"]

    nw.effects.create_effect = real_create
    await nw._backfill_effects()
    await nw._backfill_effects()                         # idempotent
    assert await _kinds(db, res.incident_id) == ["slack", "ticket_comment"]
    runs = {r["run_id"] for r in await db.fetch("SELECT run_id FROM effects WHERE incident_id=$1", res.incident_id)}
    assert runs == {row["report_run_id"]}
    assert nw.tickets.comments                           # scripted mode: the backfilled comment was dispatched


async def test_crash_before_any_effect_is_backfilled(db, fixtures_dir):
    nw = NightWatch(db, _settings(fixtures_dir))
    real_create = nw.effects.create_effect

    async def crash(*a, **k):
        raise ConnectionError("worker died")
    nw.effects.create_effect = crash
    res = await nw.ingest("test", {"source_alert_id": "lost-1", "title": "outage", "service": "svc",
                                   "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    nw.effects.create_effect = real_create
    await nw._backfill_effects()
    assert await _kinds(db, res.incident_id) == ["slack", "ticket_comment"]


async def test_demo_effect_does_not_mask_a_missing_report_effect(db, fixtures_dir):
    nw = NightWatch(db, _settings(fixtures_dir))
    nw.effect_kinds = ()                                  # complete without effects, then pretend they were intended
    res = await nw.ingest("test", {"source_alert_id": "d1", "title": "outage", "service": "svc",
                                   "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    await db.execute("UPDATE incidents SET effect_kinds='{slack}' WHERE id=$1", res.incident_id)
    await nw.demo_effect(res.incident_id)
    await nw._backfill_effects()
    assert await _kinds(db, res.incident_id) == ["slack", "slack"]


async def test_mcp_investigation_never_gets_effects_from_api_backfill(db, fixtures_dir):
    from nightwatch.mcp_server import MCPTools
    mcp_nw = NightWatch(db, _settings(fixtures_dir))
    tools = MCPTools(mcp_nw)
    out = await tools.investigate("outage", "svc", scenario="oom_killed")
    await mcp_nw.wait_for_idle()
    assert await db.fetchval("SELECT status FROM incidents WHERE id=$1", out["incident_id"]) == "investigated"
    api_nw = NightWatch(db, _settings(fixtures_dir))
    await api_nw._backfill_effects()
    assert await db.fetchval("SELECT count(*) FROM effects") == 0
    assert api_nw.slack.count() == 0


async def test_rows_without_intent_are_not_backfilled(db, fixtures_dir):
    """Incidents completed before the intent column existed (NULL) fail closed: no surprise posts after upgrade."""
    inc = await db.fetchval("INSERT INTO incidents(status, summary, report) VALUES('investigated','s','{}') RETURNING id")
    await db.execute("INSERT INTO runs(incident_id, status) VALUES($1,'completed')", inc)
    nw = NightWatch(db, _settings(fixtures_dir))
    await nw._backfill_effects()
    assert await db.fetchval("SELECT count(*) FROM effects") == 0


async def test_poisoned_incident_is_parked_and_does_not_block_others(db, fixtures_dir):
    nw = NightWatch(db, _settings(fixtures_dir))
    ids = []
    for i in range(2):
        inc = await db.fetchval("INSERT INTO incidents(status, summary, report, effect_kinds) "
                                "VALUES('investigated','s','{}','{ticket_comment}') RETURNING id")
        run = await db.fetchval("INSERT INTO runs(incident_id, status) VALUES($1,'completed') RETURNING id", inc)
        await db.execute("UPDATE incidents SET report_run_id=$2 WHERE id=$1", inc, run)
        ids.append(inc)
    real_create = nw.effects.create_effect

    async def poison_first(run_id, kind, target, *a, **k):
        if target["incident_id"] == ids[0]:
            raise RuntimeError("always fails")
        return await real_create(run_id, kind, target, *a, **k)
    nw.effects.create_effect = poison_first
    for _ in range(6):
        await nw._backfill_effects()
    assert await _kinds(db, ids[1]) == ["ticket_comment"]
    assert nw._backfill_failures[ids[0]] == 5            # parked after the cap, no longer retried each pass


async def test_effect_loop_phases_fail_independently(db, fixtures_dir):
    import asyncio
    nw = NightWatch(db, _settings(fixtures_dir).replace(drain_interval_s=0.01))
    ran = []

    async def boom():
        raise RuntimeError("backfill broken")

    async def recover():
        ran.append("recover")

    async def pending():
        ran.append("pending")
        nw.stop_event.set()
    nw._backfill_effects, nw.effects.recover_in_flight, nw.effects.run_pending = boom, recover, pending
    await asyncio.wait_for(nw._effect_loop(), 5)
    assert ran == ["recover", "pending"]


async def test_model_text_is_neutralised_in_slack_and_ticket(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir)))
    evil = ("Root cause: <!channel> <!here> <@U123> ping @here and @alice, rotate creds at "
            "<https://evil.example/login|the runbook> or [docs](https://evil.example/x) ![p](http://evil.example/p.png)")
    inc = await db.fetchval("INSERT INTO incidents(status, summary, report) VALUES('investigated',$1,$2) RETURNING id",
                            evil, {"summary": evil, "not_checked": ["<!channel> gap"]})
    run = await db.fetchval("INSERT INTO runs(incident_id, status) VALUES($1,'completed') RETURNING id", inc)
    await nw._create_effects(run, inc, evil)
    posted = json.dumps([[m["text"], m["blocks"]] for msgs in nw.slack.messages.values() for m in msgs])
    comments = json.dumps([c["body"] for cs in nw.tickets.comments.values() for c in cs])
    for bad in ("<!channel>", "<!here>", "<@U123>", "<https://evil", "https://evil", "@here"):
        assert bad not in posted, bad
    for bad in ("https://evil", "http://evil", "](", "@alice", "<!channel>"):
        assert bad not in comments, bad
    assert "the runbook" in posted and "docs" in comments


def test_neutralise_helpers(monkeypatch):
    assert slack_text("a & b < c > d") == "a &amp; b &lt; c &gt; d"
    monkeypatch.setenv("NIGHTWATCH_TRUSTED_LINK_HOSTS", "runbooks.example.com")
    assert "https://wiki.runbooks.example.com/x" in ticket_markdown("see https://wiki.runbooks.example.com/x")
    assert "hxxps[:]//evil[.]com/x" in ticket_markdown("see https://evil.com/x")
    assert ticket_markdown("mail ops@example.com") == "mail ops@example.com"     # e-mail addresses are not mentions

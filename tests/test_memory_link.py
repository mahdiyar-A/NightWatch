"""After a report: matching a prior incident, remembering the new one, and the recurrence search."""
import json
from types import SimpleNamespace

import pytest
from memory_support import make_incident, remembered, report

from nightwatch.correlation.recurrence import _search
from nightwatch.memory import after_report, annotate_prior, search


async def seed_run(db, incident_id):
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", incident_id)
    await db.execute("UPDATE incidents SET report_run_id=$2 WHERE id=$1", incident_id, run)
    return run


async def record_search(db, run_id, incident_id, mem_ids):
    out = json.dumps({"count": len(mem_ids), "results": [{"id": f"mem-{m}"} for m in mem_ids], "recall": "ambiguous"})
    await db.execute("INSERT INTO tool_calls(run_id, incident_id, tool, args_hash, output_excerpt) VALUES($1,$2,'incident_memory_search','h',$3)",
                     run_id, incident_id, out)


@pytest.mark.asyncio
async def test_prior_incident_is_noted_only_when_current_evidence_overlaps(db):
    old = await make_incident(db, rep=report(cites=("deploy-001", "log-001")))
    await remembered(db, old)
    await db.execute("UPDATE incident_memory SET status='trusted'")
    mem = await db.fetchval("SELECT id FROM incident_memory")
    # new incident cites the same evidence ids -> matched; one with unrelated evidence -> not matched
    same = await make_incident(db, rep=report(cites=("deploy-001",)))
    other = await make_incident(db, rep=report("Different cause", cites=("k8s-009",)))
    for iid in (same, other):
        run = await seed_run(db, iid)
        await record_search(db, run, iid, [mem])
    settings = SimpleNamespace(recurrence_mode="live")
    assert await annotate_prior(db, settings, same, await db.fetchval("SELECT report_run_id FROM incidents WHERE id=$1", same)) == old
    assert await annotate_prior(db, settings, other, await db.fetchval("SELECT report_run_id FROM incidents WHERE id=$1", other)) is None
    rep = await db.fetchval("SELECT report FROM incidents WHERE id=$1", same)
    assert rep["hypotheses"][0]["prior_incident"] == old and rep["hypotheses"][0]["prior_status"] == "trusted"
    assert f"matches incident #{old} (trusted)" in rep["markdown"] and "not on the earlier conclusion" in rep["markdown"]
    assert await db.fetchval("SELECT recurrence_of FROM incidents WHERE id=$1", same) == old
    assert "prior_incident" not in (await db.fetchval("SELECT report FROM incidents WHERE id=$1", other))["hypotheses"][0]
    assert await db.fetchval("SELECT recurrence_of FROM incidents WHERE id=$1", other) is None


@pytest.mark.asyncio
async def test_shadow_mode_and_candidates_never_set_recurrence_of(db):
    old = await make_incident(db, rep=report())
    await remembered(db, old)                                               # stays a candidate
    mem = await db.fetchval("SELECT id FROM incident_memory")
    new = await make_incident(db, rep=report())
    run = await seed_run(db, new)
    await record_search(db, run, new, [mem])
    assert await annotate_prior(db, SimpleNamespace(recurrence_mode="live"), new, run) is None   # candidate: annotated, not linked
    assert (await db.fetchval("SELECT report FROM incidents WHERE id=$1", new))["hypotheses"][0]["prior_incident"] == old
    assert await db.fetchval("SELECT recurrence_of FROM incidents WHERE id=$1", new) is None
    await db.execute("UPDATE incident_memory SET status='trusted'")
    assert await annotate_prior(db, SimpleNamespace(recurrence_mode="shadow"), new, run) == old
    assert await db.fetchval("SELECT recurrence_of FROM incidents WHERE id=$1", new) is None


@pytest.mark.asyncio
async def test_after_report_remembers_and_never_raises(db, monkeypatch):
    iid = await make_incident(db, rep=report())
    run = await seed_run(db, iid)
    await after_report(db, SimpleNamespace(recurrence_mode="shadow"), iid, run)
    assert await db.fetchval("SELECT count(*) FROM incident_memory WHERE incident_id=$1", iid) == 1
    monkeypatch.setenv("NIGHTWATCH_MEMORY", "off")
    second = await make_incident(db, rep=report())
    await after_report(db, SimpleNamespace(recurrence_mode="shadow"), second, await seed_run(db, second))
    assert await db.fetchval("SELECT count(*) FROM incident_memory WHERE incident_id=$1", second) == 0
    class Broken:
        async def fetchrow(self, *a):
            raise RuntimeError("down")
    monkeypatch.setenv("NIGHTWATCH_MEMORY", "on")
    await after_report(Broken(), SimpleNamespace(recurrence_mode="live"), 1, 1)      # swallowed


@pytest.mark.asyncio
async def test_recurrence_search_puts_memory_matches_first_then_falls_back_to_recency(db):
    a = await make_incident(db, title="checkout oom", rep=report("Memory limit too low for checkout"))
    b = await make_incident(db, title="unrelated one", service="x", rep=None)
    c = await make_incident(db, title="unrelated two", service="y", rep=None)
    await remembered(db, a)
    cur = await make_incident(db, title="checkout oom again", service="checkout-api", rep=None)
    got = await _search(db, "default", cur, {"limit": 3})
    assert [r["id"] for r in got] == [a, c, b]                              # memory match first, then newest first
    no_memory = await _search(db, "default", c, {"limit": 5})
    assert [r["id"] for r in no_memory] == [b, a]                           # nothing ranked -> plain newest-first listing


@pytest.mark.asyncio
async def test_orchestrated_run_stores_a_candidate_note_and_the_second_run_can_search_it(db, fixtures_dir):
    from nightwatch.config import Settings
    from nightwatch.orchestrator import NightWatch
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off"))
    first = await nw.ingest("test", {"source_alert_id": "m1", "title": "checkout outage", "service": "service", "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    row = await db.fetchrow("SELECT status, root_cause, trust FROM incident_memory WHERE incident_id=$1", first.incident_id)
    assert row is not None and row["status"] == "candidate" and row["root_cause"]
    assert "history" in nw.roles.get("history_reader").tools
    # the note is reachable through the same registry the orchestrator builds, and never short-circuits anything:
    from nightwatch.adapters.registry import build_registry_from_env
    from nightwatch.memory import MemoryProvider
    registry = build_registry_from_env(nw.settings, None, extra_providers=[MemoryProvider(db, nw.settings)])
    assert registry.available_capabilities() == {"history"}
    second = await nw.ingest("test", {"source_alert_id": "m2", "title": "checkout outage again", "service": "service", "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    assert await db.fetchval("SELECT status FROM incidents WHERE id=$1", second.incident_id) == "investigated"
    assert await db.fetchval("SELECT count(*) FROM tool_calls WHERE incident_id=$1", second.incident_id) > 0   # still investigated for real

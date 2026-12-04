"""Incident memory: remember, search ranking, org isolation, margin gate, tool wiring."""
import json
from types import SimpleNamespace

import pytest
from memory_support import hypothesis, make_incident, remembered, report

from nightwatch.adapters.registry import build_registry_from_env
from nightwatch.memory import MemoryProvider, pick_candidate, recall_level, remember, search, signature
from nightwatch.providers.base import CallContext
from nightwatch.providers.fixtures import FixtureProvider


@pytest.mark.asyncio
async def test_remember_is_idempotent_and_code_selected(db):
    iid = await make_incident(db, rep=report())
    first = await remember(db, iid)
    assert first is not None and await remember(db, iid) is None          # UNIQUE(incident_id) keeps the first note
    row = await db.fetchrow("SELECT * FROM incident_memory WHERE incident_id=$1", iid)
    assert (row["status"], row["confidence"], row["trust"]) == ("candidate", "strong", 0.5)
    assert row["root_cause"].startswith("Memory limit too low") and row["evidence_ids"] == ["deploy-001", "log-001"]
    assert row["resolution"] == "Raise the memory limit to 1Gi" and row["service"] == "checkout-api"
    assert set(row["signature"].split()) >= {"checkout", "api", "pods", "oomkilled"}
    assert await db.fetchval("SELECT count(*) FROM incident_memory") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rep", [
    None, {}, report(confidence="weak"), report(confidence="inconclusive"), report(partial=True),
    {**report(), "unfinished_reason": "time_limit"}, {**report(), "verification": {"verdict": "refuted"}},
    {**report(), "hypotheses": []}, {**report(), "hypotheses": [hypothesis("  ")]}])
async def test_only_confident_complete_unrefuted_reports_are_remembered(db, rep):
    iid = await make_incident(db, rep=rep)
    assert await remember(db, iid) is None
    assert await db.fetchval("SELECT count(*) FROM incident_memory") == 0


def test_top_ranked_hypothesis_wins_and_signals_follow_citations():
    rep = report(signals=[{"kind": "oom_killed", "evidence_ids": ["log-001"]}, {"kind": "disk_full", "evidence_ids": ["x"]}])
    rep["hypotheses"] = [hypothesis("second", rank=2), hypothesis("first cause", rank=1)]
    cand = pick_candidate(rep)
    assert cand.root_cause == "first cause" and cand.signal_kinds == ["oom_killed"]


@pytest.mark.asyncio
async def test_remember_never_raises(db):
    assert await remember(db, 987654) is None
    class Broken:
        async def fetchrow(self, *a):
            raise RuntimeError("db down")
    assert await remember(Broken(), 1) is None


@pytest.mark.asyncio
async def test_search_ranks_filters_and_isolates_orgs(db):
    a = await make_incident(db, title="checkout-api OOMKilled", rep=report("Container memory limit too low caused OOMKilled restarts"))
    b = await make_incident(db, title="search latency", service="search", rep=report("Expired TLS certificate on the search ingress", cites=("c1",), actions=("Renew the certificate",)))
    other = await make_incident(db, org="acme", rep=report("Container memory limit too low caused OOMKilled restarts"))
    for i in (a, b, other):
        await remember(db, i)
    found = await search(db, "default", "pods OOMKilled memory limit")
    assert [r["incident_id"] for r in found["results"]] == [a]            # other org never leaks, certificate row not matched
    assert found["results"][0]["id"].startswith("mem-") and found["results"][0]["status"] == "candidate"
    assert (await search(db, "acme", "memory limit"))["results"][0]["incident_id"] == other
    assert (await search(db, "default", "memory limit", service="search"))["count"] == 0
    assert (await search(db, "default", "the and of"))["recall"] == "none"   # nothing searchable left
    assert (await search(db, "default", "memory", exclude_incident=a))["count"] == 0


@pytest.mark.asyncio
async def test_hostile_query_text_cannot_inject_tsquery_syntax(db):
    a = await make_incident(db, rep=report())
    await remember(db, a)
    for q in ["memory' | !!( & :* <->", "memory); DROP TABLE incident_memory;--", "\x00 memory", "(((", "a:*b"]:
        out = await search(db, "default", q)
        assert out["recall"] in ("none", "ambiguous", "strong")
    assert await db.fetchval("SELECT count(*) FROM incident_memory") == 1


def row(score, status="trusted"):
    return {"score": score, "status": status}


def test_margin_gate_table():
    assert recall_level([], 0.1, 0.05) == "none"
    assert recall_level([row(0.4)], 0.1, 0.05) == "strong"                       # one clear trusted match
    assert recall_level([row(0.4), row(0.2)], 0.1, 0.05) == "strong"
    assert recall_level([row(0.4), row(0.38)], 0.1, 0.05) == "ambiguous"         # runner-up too close
    assert recall_level([row(0.05)], 0.1, 0.05) == "ambiguous"                   # below the score floor
    assert recall_level([row(0.4, "candidate")], 0.1, 0.05) == "ambiguous"       # never trusted by a human
    assert recall_level([row(0.4), row(0.4, "candidate")], 0.1, 0.05) == "ambiguous"


@pytest.mark.asyncio
async def test_two_near_identical_past_incidents_are_ambiguous_even_when_trusted(db):
    ids = [await make_incident(db, rep=report("Memory limit too low for checkout-api")) for _ in range(2)]
    for i in ids:
        await remember(db, i)
    await db.execute("UPDATE incident_memory SET status='trusted'")
    out = await search(db, "default", "memory limit checkout-api")
    assert out["count"] == 2 and out["recall"] == "ambiguous"


@pytest.mark.asyncio
async def test_distinct_trusted_match_is_strong(db):
    good = await make_incident(db, rep=report("Memory limit too low for checkout-api, pods OOMKilled"))
    await make_incident(db, title="unrelated", rep=report("Expired certificate"))
    await remember(db, good)
    await db.execute("UPDATE incident_memory SET status='trusted'")
    out = await search(db, "default", "pods OOMKilled memory limit checkout-api")
    assert out["recall"] == "strong" and out["results"][0]["incident_id"] == good


@pytest.mark.asyncio
async def test_decayed_trust_filters_old_rows_and_is_reported_at_read_time(db):
    iid = await make_incident(db, rep=report())
    await remember(db, iid)
    await db.execute("UPDATE incident_memory SET updated_at = clock_timestamp() - interval '30 days'")
    out = await search(db, "default", "memory limit deploy")
    assert out["count"] == 1 and out["results"][0]["trust"] == pytest.approx(0.5 * 0.99 ** 30, abs=0.01)
    await db.execute("UPDATE incident_memory SET updated_at = clock_timestamp() - interval '60 days'")   # 0.5*0.99^60 = 0.27 < 0.3
    assert (await search(db, "default", "memory limit deploy"))["count"] == 0
    assert await db.fetchval("SELECT trust FROM incident_memory") == pytest.approx(0.5)                   # stored value untouched


@pytest.mark.asyncio
async def test_tool_is_registered_read_only_and_excludes_current_incident(db, fixtures_dir):
    old = await make_incident(db, rep=report())
    cur = await make_incident(db, rep=report())
    await remember(db, old)
    await remember(db, cur)
    provider = MemoryProvider(db)
    spec = provider.tools[0]
    assert (spec.name, spec.capability, spec.mutates, spec.cacheable) == ("incident_memory_search", "history", False, True)
    registry = build_registry_from_env(None, FixtureProvider(fixtures_dir / "oom_killed"), extra_providers=[provider])
    assert registry.provider_for("incident_memory_search") is provider and "history" in registry.available_capabilities()
    ctx = CallContext(run_id=1, incident_id=cur, agent_id="a", role="history_reader", db=db)
    res = await provider.call("incident_memory_search", {"query": "memory limit deploy"}, ctx)
    body = json.loads(res.content)
    assert [r["incident_id"] for r in body["results"]] == [old] and body["recall"] == "ambiguous"
    assert "<untrusted_memory>" in body["results"][0]["root_cause"] and "_row" not in body["results"][0]
    assert await db.fetchval("SELECT uses FROM incident_memory WHERE incident_id=$1", old) == 1
    bad = await provider.call("incident_memory_search", {"query": "  "}, ctx)
    assert bad.is_error and (await provider.call("nope", {}, ctx)).is_error


@pytest.mark.asyncio
async def test_signature_is_stable_wording():
    assert signature("CRITICAL: checkout-api pods OOMKilled (3 restarts) 2026") == signature("checkout-api pods oomkilled  restarts")
    assert signature(None) == ""

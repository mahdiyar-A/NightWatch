"""T2: correlation (topology + time + similarity) and the recurrence agent."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from nightwatch import metrics
from nightwatch.config import Settings
from nightwatch.correlation import (BagOfWordsSimilarity, Correlator, EmbeddingSimilarity, SimilarityStrategy,
                                    TimeStrategy, Topology, TopologyStrategy, check_recurrence, default_topology)
from nightwatch.correlation.strategies import AlertView, Candidate
from nightwatch.intake import ingest_alert
from nightwatch.llm import FakeLLM, LLMError, text_response, tool_response
from test_t1_support import _p12_db, db  # noqa: F401  (private database)


def S(**kw) -> Settings:
    base = dict(corr_mode="live", recurrence_mode="live", max_concurrent=1000, max_per_window=100_000,
                max_per_hour=100_000)
    base.update(kw)
    return Settings(**base)


async def start(incident_id, request):
    return None


# Three simultaneous outages in disjoint service families. Each is a burst of related alerts on
# services that sit next to each other in the default topology, interleaved with the others.
OUTAGES = {
    "checkout-db": ("high", [
        ("checkout-api", "p99 latency above 2s on checkout"), ("checkout-api", "checkout 5xx error rate elevated"),
        ("payments-api", "payment authorisation timeouts"), ("postgres-primary", "connection pool exhausted"),
        ("postgres-primary", "replication lag growing on primary"), ("checkout-api", "checkout requests queueing"),
        ("payments-api", "payments-api cannot reach database"), ("postgres-primary", "too many clients already"),
        ("checkout-api", "cart submit failures spike"), ("payments-api", "refund endpoint returning 500"),
        ("postgres-primary", "slow queries over 5s on primary"), ("checkout-api", "checkout health check failing"),
        ("payments-api", "payments queue depth rising"), ("postgres-primary", "lock wait timeouts on orders table")]),
    "search-cluster": ("medium", [
        ("elasticsearch", "cluster health yellow, unassigned shards"), ("search-api", "search queries timing out"),
        ("elasticsearch", "heap usage above 90 percent on data node"), ("search-api", "search 503 rate elevated"),
        ("elasticsearch", "node left the cluster"), ("search-api", "autocomplete returning empty results"),
        ("elasticsearch", "shard relocation stuck"), ("search-api", "search latency p95 breach"),
        ("elasticsearch", "indexing rejected, queue full"), ("search-api", "search error budget burning fast"),
        ("elasticsearch", "disk watermark exceeded")]),
    "mail-backlog": ("low", [
        ("email-gateway", "smtp relay rejecting connections"), ("notification-worker", "notification send failures rising"),
        ("email-gateway", "bounce rate above 20 percent"), ("notification-worker", "retry queue growing"),
        ("email-gateway", "provider rate limit hit"), ("notification-worker", "digest job running late"),
        ("email-gateway", "tls handshake errors to relay"), ("notification-worker", "dead letter queue not empty"),
        ("email-gateway", "outbound queue stuck"), ("notification-worker", "worker restarts looping"),
        ("email-gateway", "delivery delays over 30 minutes"), ("notification-worker", "email batch size shrinking")]),
}


def interleaved():
    """[(outage, n, service, title, severity)] round-robin across the three outages."""
    out, longest = [], max(len(v[1]) for v in OUTAGES.values())
    for i in range(longest):
        for name, (sev, alerts) in OUTAGES.items():
            if i < len(alerts):
                svc, title = alerts[i]
                out.append((name, i, svc, title, sev))
    return out


async def replay(db, settings, **kw):
    for name, i, svc, title, sev in interleaved():
        await ingest_alert(db, settings, "prom", {"id": f"{name}-{i}", "title": title, "service": svc,
                                                  "severity": sev, "outage": name}, start_run=start, **kw)
    return await db.fetch("SELECT id, source_alert_id, incident_id, correlation FROM alerts ORDER BY id")


# --------------------------------------------------------------------------- strategies

def test_total_alert_counts_match_brief():
    assert all(10 <= len(v[1]) <= 15 for v in OUTAGES.values()) and len(OUTAGES) == 3


def test_time_strategy_boundaries():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cand = lambda: Candidate(1, ("a",), ("x",), t0, 1)  # noqa: E731
    st = TimeStrategy(300)
    at = lambda secs: st.score(AlertView("t", "a", "t", t0 + timedelta(seconds=secs)), cand())  # noqa: E731
    assert at(0) == 1.0 and at(150) == pytest.approx(0.5) and at(299) == pytest.approx(1 / 300)
    assert at(300) == 0.0 and at(1000) == 0.0 and at(-1) == 0.0


def test_topology_scores_same_direct_and_two_hops_and_unknown():
    topo = default_topology()
    assert topo.relatedness("checkout-api", "CHECKOUT-API") == 1.0
    assert topo.relatedness("checkout-api", "payments-api") == 0.8          # downstream
    assert topo.relatedness("payments-api", "checkout-api") == 0.8          # upstream (symmetric)
    assert topo.relatedness("checkout-api", "redis-cache") == 0.4           # two hops
    assert topo.relatedness("checkout-api", "elasticsearch") == 0.0
    assert topo.relatedness("checkout-api", None) == 0.0
    assert topo.relatedness("ghost-a", "ghost-b") == 0.0
    assert Topology({"a": ["b"]}).relatedness("b", "a") == 0.8


def test_broken_topology_file_degrades_to_same_service(tmp_path):
    bad = tmp_path / "t.yaml"
    bad.write_text("dependencies: [not, a, map", encoding="utf-8")
    topo = Topology.load(bad)
    assert topo.relatedness("a", "a") == 1.0 and topo.relatedness("a", "b") == 0.0
    assert Topology.load(tmp_path / "missing.yaml").relatedness("a", "a") == 1.0


def test_similarity_is_deterministic_and_embedding_backend_plugs_in():
    bow = BagOfWordsSimilarity()
    assert bow.similarity("db pool exhausted", "db pool exhausted") == pytest.approx(1.0)
    assert bow.similarity("db pool exhausted", "tls cert expired") == 0.0
    assert 0 < bow.similarity("db pool exhausted on api", "api db slow") < 1
    assert bow.similarity("", "x") == 0.0
    calls = []
    emb = EmbeddingSimilarity(lambda t: (calls.append(t), [1.0, 0.0] if "db" in t else [0.0, 1.0])[1])
    assert emb.similarity("db a", "db b") == pytest.approx(1.0) and emb.similarity("db a", "net") == 0.0
    emb.similarity("db a", "db b")
    assert calls.count("db a") == 1                                          # memoised
    c = Candidate(1, ("a",), ("db slow", "cache miss"), datetime.now(timezone.utc), 1)
    assert SimilarityStrategy(emb).score(AlertView("db", "a", "db", c.last_alert_at), c) == pytest.approx(1.0)


# --------------------------------------------------------------------------- correlation

async def test_t2_three_outages_become_three_incidents_live(db):
    rows = await replay(db, S())
    incidents = await db.fetch("SELECT id, alert_count FROM incidents ORDER BY id")
    assert len(incidents) == 3
    assert sorted(i["alert_count"] for i in incidents) == sorted(len(v[1]) for v in OUTAGES.values())
    by_outage: dict[str, set[int]] = {}
    for r in rows:
        by_outage.setdefault(r["source_alert_id"].rsplit("-", 1)[0], set()).add(r["incident_id"])
    assert all(len(ids) == 1 for ids in by_outage.values())                  # an outage never split
    assert len({next(iter(v)) for v in by_outage.values()}) == 3             # and never fused with another
    c = rows[3]["correlation"]
    assert c["decision"] in ("merge", "new") and set(c["scores"]) == {"topology", "time", "similarity"}


async def test_t2_shadow_logs_the_same_decisions_but_merges_nothing(db):
    live_rows = await replay(db, S(corr_mode="live"))
    live = [r["correlation"]["decision"] for r in live_rows]
    await db.reset()
    metrics.reset()
    shadow_rows = await replay(db, S(corr_mode="shadow"))
    shadow = [r["correlation"]["decision"] for r in shadow_rows]
    assert shadow == live and live.count("merge") == len(live) - 3
    assert all(r["correlation"]["shadow"] for r in shadow_rows)
    assert await db.fetchval("SELECT count(*) FROM incidents") == len(shadow_rows)     # nothing merged
    assert await db.fetchval("SELECT max(alert_count) FROM incidents") == 1
    assert metrics.total("correlation_shadow_would_merge_total") == len(live) - 3


async def test_t2_off_mode_never_merges_and_records_why(db):
    rows = await replay(db, S(corr_mode="off"))
    assert await db.fetchval("SELECT count(*) FROM incidents") == len(rows)
    assert {r["correlation"]["reason"] for r in rows} == {"off"}


async def test_t2_ambiguous_pairs_stay_separate(db):
    s = S()

    async def pair(first, second, gap_s):
        await db.reset()
        a = await ingest_alert(db, s, "p", {"id": "1", **first}, start_run=start)
        await db.execute("UPDATE incidents SET last_alert_at = last_alert_at - make_interval(secs => $2::float8) "
                         "WHERE id=$1", a.incident_id, float(gap_s))
        b = await ingest_alert(db, s, "p", {"id": "2", **second}, start_run=start)
        return a, b

    # related services but the alerts are far apart and about different things: 0.4 + ~0.03 + 0 < 0.6
    a, b = await pair({"title": "checkout latency high", "service": "checkout-api"},
                      {"title": "promo email template typo", "service": "payments-api"}, 270)
    assert not b.merged and b.correlation["reason"] == "below_threshold" and b.correlation["score"] < 0.6
    # same service, nearly at the window edge, nothing in common: 0.5 + 0.03 + 0 < 0.6
    a, b = await pair({"title": "disk usage warning", "service": "billing-api"},
                      {"title": "unrelated login spike", "service": "billing-api"}, 285)
    assert not b.merged
    # identical text, unrelated services, same instant: 0 + 0.3 + 0.2*sim < 0.6
    a, b = await pair({"title": "error rate high", "service": "billing-api"},
                      {"title": "error rate high", "service": "search-api"}, 0)
    assert not b.merged and b.correlation["scores"]["topology"] == 0.0
    # control: same service at the same instant does merge, and topology dominates the score
    a, b = await pair({"title": "disk usage warning", "service": "billing-api"},
                      {"title": "unrelated login spike", "service": "billing-api"}, 0)
    assert b.merged and b.incident_id == a.incident_id
    assert b.correlation["strategy"] == "topology" and b.correlation["scores"]["topology"] == 1.0
    assert b.correlation["score"] >= 0.6


async def test_t2_group_stops_growing_at_cap(db):
    s = S()
    for i in range(120):
        await ingest_alert(db, s, "p", {"id": f"g{i}", "title": f"retry storm attempt {i}", "service": "billing-api"},
                           start_run=start)
    counts = [r["alert_count"] for r in await db.fetch("SELECT alert_count FROM incidents ORDER BY id")]
    assert counts == [50, 50, 20] and max(counts) <= s.corr_group_cap
    capped = await db.fetchrow("SELECT correlation FROM alerts WHERE source_alert_id='g50'")
    assert capped["correlation"]["reason"] == "group_cap" and capped["correlation"]["decision"] == "new"
    assert await db.fetchval("SELECT count(*) FROM alerts WHERE incident_id IS NULL") == 0


class Raising:
    def __init__(self, name):
        self.name = name

    def score(self, alert, cand):
        raise RuntimeError("model endpoint down")


async def test_t2_raising_strategy_scores_zero_and_never_breaks_intake(db):
    s = S()
    corr = Correlator(s, strategies=[Raising("topology"), TimeStrategy(s.corr_window_s), SimilarityStrategy()])
    a = await ingest_alert(db, s, "p", {"id": "1", "title": "api errors", "service": "billing-api"},
                           start_run=start, correlator=corr)
    b = await ingest_alert(db, s, "p", {"id": "2", "title": "api errors again", "service": "billing-api"},
                           start_run=start, correlator=corr)
    assert a.incident_id and b.incident_id and b.admission is not None       # intake carried on
    assert b.correlation["errors"] == ["topology"] and b.correlation["scores"]["topology"] == 0.0
    assert not b.merged                                                      # time+similarity alone (<= 0.5) can't reach 0.6
    assert metrics.get("correlation_strategy_errors_total", strategy="topology") >= 1


async def test_t2_correlator_crash_inside_db_work_does_not_poison_the_transaction(db):
    s = S()

    class Exploding(Correlator):
        async def _decide(self, conn, org, alert, received_at, mode):
            await conn.execute("SELECT 1/0")          # a real database error inside the transaction
            raise AssertionError("unreachable")

    res = await ingest_alert(db, s, "p", {"id": "1", "title": "t", "service": "x"}, start_run=start,
                             correlator=Exploding(s))
    assert res.incident_id and res.correlation["reason"] == "error" and not res.merged
    assert res.admission.decision == "dispatched"
    row = await db.fetchrow("SELECT incident_id, correlation FROM alerts WHERE id=$1", res.alert_id)
    assert row["incident_id"] == res.incident_id and row["correlation"]["reason"] == "error"


# --------------------------------------------------------------------------- recurrence

async def seed_pair(db, newer_status="new"):
    old = await db.fetchval("""INSERT INTO incidents(status, title, service, severity, summary)
        VALUES ('investigated','checkout OOMKilled','checkout-api','high','Memory limit too low after v41 rollout') RETURNING id""")
    new = await db.fetchval("INSERT INTO incidents(status, title, service, severity) VALUES ($1,'checkout restarting','checkout-api','high') RETURNING id", newer_status)
    return old, new


def verdict_script(old, **verdict):
    return [tool_response("search_incidents", {"service": "checkout-api"}),
            tool_response("get_incident", {"incident_id": old}),
            tool_response("report_recurrence", verdict)]


async def recurrence_of(db, iid):
    return await db.fetchval("SELECT recurrence_of FROM incidents WHERE id=$1", iid)


async def test_recurrence_live_links_valid_older_incident_using_read_tools(db):
    old, new = await seed_pair(db)
    llm = FakeLLM(verdict_script(old, recurrence_of=old, reasoning="same OOM after rollout"))
    v = await check_recurrence(db, S(), llm, new)
    assert (v.recurrence_of, v.proposed, v.reason) == (old, old, "verdict")
    assert await recurrence_of(db, new) == old
    # the model really saw data from the read tools, and never itself
    seen = llm.calls[1].messages[-1].content
    assert "checkout OOMKilled" in seen and "checkout restarting" not in seen
    assert llm.calls[0].tool_choice == "any" and llm.calls[0].purpose == "recurrence"
    ev = await db.fetchrow("SELECT payload FROM run_events WHERE kind='recurrence_verdict'")
    assert ev["payload"]["applied"] == old and ev["payload"]["incident_id"] == new


async def test_recurrence_shadow_logs_but_changes_nothing(db):
    old, new = await seed_pair(db)
    llm = FakeLLM(verdict_script(old, recurrence_of=old, reasoning="same"))
    v = await check_recurrence(db, S(), llm, new, mode="shadow")
    assert (v.recurrence_of, v.proposed) == (None, old)
    assert await recurrence_of(db, new) is None
    ev = await db.fetchrow("SELECT payload FROM run_events WHERE kind='recurrence_verdict'")
    assert ev["payload"]["proposed"] == old and ev["payload"]["applied"] is None


async def test_recurrence_off_makes_no_model_call(db):
    old, new = await seed_pair(db)
    llm = FakeLLM()
    v = await check_recurrence(db, S(), llm, new, mode="off")
    assert v.reason == "off" and llm.calls == [] and await recurrence_of(db, new) is None
    assert (await check_recurrence(db, S(), None, new, mode="live")).reason == "off"


class Hang:
    async def complete(self, **kw):
        await asyncio.sleep(30)


@pytest.mark.parametrize("name,script,reason", [
    ("invalid id", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": 9999, "reasoning": "x"})], "invalid_id"),
    ("self reference", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": n, "reasoning": "x"})], "self_reference"),
    ("newer incident", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": n + 1, "reasoning": "x"})], "invalid_id"),
    ("string garbage id", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": "the old one", "reasoning": "x"})], "invalid_id"),
    ("bool id", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": True, "reasoning": "x"})], "invalid_id"),
    ("verdict key missing", lambda o, n: [tool_response("report_recurrence", {"reasoning": "unsure"})], "no_verdict"),
    ("prose instead of tool", lambda o, n: [text_response("it is probably the same")], "no_verdict"),
    ("never terminates", lambda o, n: [tool_response("search_incidents", {})] * 20, "no_verdict"),
    ("model error", lambda o, n: [LLMError("overloaded")], "error"),
    ("unexpected exception", lambda o, n: [RuntimeError("boom")], "error"),
    ("explicit new", lambda o, n: [tool_response("report_recurrence", {"recurrence_of": None, "reasoning": "different cause"})], "verdict"),
])
async def test_recurrence_defaults_to_new_on_any_doubt(db, name, script, reason):
    old, new = await seed_pair(db)
    v = await check_recurrence(db, S(), FakeLLM(script(old, new)), new, mode="live", max_turns=4)
    assert v.reason == reason and v.recurrence_of is None and v.proposed is None, name
    assert await recurrence_of(db, new) is None


async def test_recurrence_timeout_defaults_to_new(db):
    old, new = await seed_pair(db)
    v = await check_recurrence(db, S(), Hang(), new, mode="live", timeout_s=0.2)
    assert v.reason == "timeout" and v.recurrence_of is None and await recurrence_of(db, new) is None


async def test_recurrence_tool_errors_are_reported_to_the_model_not_raised(db):
    old, new = await seed_pair(db)
    llm = FakeLLM([tool_response("get_incident", {"incident_id": "abc"}), tool_response("nope", {}),
                   tool_response("report_recurrence", {"recurrence_of": old, "reasoning": "ok"})])
    v = await check_recurrence(db, S(), llm, new, mode="live")
    assert v.recurrence_of == old
    assert "must be an integer" in llm.calls[1].messages[-1].content and "unknown tool" in llm.calls[2].messages[-1].content


async def test_ingest_runs_recurrence_only_for_brand_new_incidents(db):
    s = S()
    old = await db.fetchval("INSERT INTO incidents(status, title, service) VALUES ('investigated','x','billing-api') RETURNING id")
    await db.execute("UPDATE incidents SET last_alert_at = last_alert_at - interval '1 hour'")
    llm = FakeLLM([tool_response("report_recurrence", {"recurrence_of": old, "reasoning": "same"})])
    first = await ingest_alert(db, s, "p", {"id": "1", "title": "disk full", "service": "billing-api"},
                               start_run=start, llm=llm)
    assert first.recurrence.recurrence_of == old and await recurrence_of(db, first.incident_id) == old
    merged = await ingest_alert(db, s, "p", {"id": "2", "title": "disk full again", "service": "billing-api"},
                                start_run=start, llm=llm)
    assert merged.merged and merged.recurrence is None and len(llm.calls) == 1
    quiet = await ingest_alert(db, s.replace(recurrence_mode="off"), "p", {"id": "3", "title": "z", "service": "q"},
                               start_run=start, llm=llm)
    assert quiet.recurrence is None and len(llm.calls) == 1

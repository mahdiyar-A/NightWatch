"""Analyzer framework: one signal per fault scenario, never raises, and the recording gateway is a pure observer."""
from __future__ import annotations

import json

import pytest
from hypothesis import given, settings as hsettings, strategies as st
from test_analyzers_kubernetes import records

from nightwatch import analyzers, metrics
from nightwatch.analyzers import Records, RecordingGateway, ingest, run_analyzers
from nightwatch.providers import FixtureProvider, ProviderRegistry
from nightwatch.providers.base import CallContext, ToolResult
from nightwatch.providers.simple_gateway import SimpleGateway

EXPECTED = {  # scenario -> the only signal kinds code should find in ALL of its records
    "bad_deploy": set(), "cpu_throttling": {"cpu_throttled"}, "crash_loop_bad_config": {"crash_loop"},
    "db_pool_exhausted": {"db_pool_exhausted"}, "dependency_timeout": {"dependency_timeout"},
    "disk_full": {"disk_full"}, "dns_failure": {"dns_failure"}, "expired_certificate": {"cert_expired"},
    "image_pull_backoff": {"image_pull_failure"}, "no_endpoints": {"no_endpoints"}, "oom_killed": {"oom_killed"},
    "rate_limited_upstream": {"rate_limited"},
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_each_fault_scenario_yields_exactly_its_signal(name):
    assert {s.kind for s in run_analyzers(records(name))} == EXPECTED[name]


def test_keywords_cover_every_analyzer():
    assert {a.name for a in analyzers.ANALYZERS} == set(analyzers.SIGNAL_KEYWORDS)


json_leaf = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=True), st.text(max_size=30))
json_any = st.recursive(json_leaf, lambda c: st.one_of(st.lists(c, max_size=4),
                                                       st.dictionaries(st.text(max_size=12), c, max_size=5)),
                        max_leaves=25)
record_like = st.fixed_dictionaries({"id": st.text(min_size=1, max_size=8)}, optional={
    "ts": json_any, "message": json_any, "level": json_any, "kind": json_any, "status": json_any,
    "object": json_any, "points": json_any, "metric": json_any, "service": json_any, "name": json_any})


@hsettings(max_examples=200, deadline=None)
@given(rows=st.lists(record_like, max_size=8), cap=st.sampled_from([None, "logs", "metrics", "runtime_state",
                                                                     "change_history", "tickets"]))
def test_run_analyzers_never_raises_on_arbitrary_json(rows, cap):
    rec = Records()
    ingest(rec, json.dumps({"results": rows}, default=str), cap)
    rec.k8s += [r for r in rows if isinstance(r, dict)]        # also force odd shapes into every bucket
    rec.metrics += [r for r in rows if isinstance(r, dict)]
    rec.logs += [r for r in rows if isinstance(r, dict)]
    for s in run_analyzers(rec):
        assert s.strength in ("strong", "moderate") and s.evidence_ids


def test_a_raising_analyzer_is_skipped_and_counted(monkeypatch):
    class Boom:
        name = "boom"

        def analyze(self, rec):
            raise RuntimeError("bug")
    metrics.reset()
    monkeypatch.setattr(analyzers, "ANALYZERS", [Boom(), *analyzers.ANALYZERS])
    assert {s.kind for s in run_analyzers(records("oom_killed"))} == {"oom_killed"}
    assert metrics.get("analyzer_errors", analyzer="boom") == 1


def test_ingest_ignores_non_json_and_dedupes():
    rec = Records()
    assert ingest(rec, "summarized: lots of errors", "logs") == 0
    assert ingest(rec, json.dumps({"error": "x"}), "logs") == 0
    row = {"id": "log-1", "ts": "2026-01-01T00:00:00Z", "message": "m"}
    assert ingest(rec, json.dumps({"results": [row, row, {"no": "id"}, 7]}), "logs") == 1
    assert ingest(rec, json.dumps({"results": [row]}), "logs") == 0
    assert rec.logs == [row] and rec.capability == {"log-1": "logs"}


def test_unknown_capability_buckets_by_shape():
    rec = Records()
    ingest(rec, json.dumps({"results": [{"id": "m", "metric": "x", "points": []}, {"id": "p", "kind": "pod", "status": {}},
                                        {"id": "d", "sha": "abc", "ts": "t"}, {"id": "t", "title": "ticket"}]}), None)
    assert [len(rec.metrics), len(rec.k8s), len(rec.changes), len(rec.other)] == [1, 1, 1, 1]


async def test_recording_gateway_records_what_investigators_saw(fixtures_dir):
    inner = SimpleGateway(ProviderRegistry([FixtureProvider.for_scenario(fixtures_dir, "oom_killed")]))
    gw = RecordingGateway(inner)
    ctx = CallContext(run_id=1, incident_id=1, agent_id="a", role="r")
    res = await gw.call(ctx, "k8s_get", {"kind": "pod"})
    direct = await inner.call(ctx, "k8s_get", {"kind": "pod"})
    assert res.content == direct.content                              # the result is handed back untouched
    assert {r["id"] for r in gw.records.k8s} >= {"k8s-001", "k8s-n01"} and gw.records.capability["k8s-001"] == "runtime_state"
    bad = await gw.call(ctx, "logs_query", {"service": "checkout-api"})   # missing window -> error result
    assert bad.is_error and not gw.records.logs
    refused = await gw.call(ctx, "restart_service", {"service": "x"})
    assert refused.refused and len(gw.records) == 4
    assert gw.available_capabilities() == inner.available_capabilities() and gw.registry is inner.registry


async def test_recording_failure_fails_open(monkeypatch):
    class Inner:
        def available_capabilities(self):
            raise RuntimeError("capabilities unavailable")

        async def call(self, ctx, tool, args):
            return ToolResult(json.dumps({"results": [{"id": "x", "message": "m", "ts": "t"}]}))
    metrics.reset()
    gw = RecordingGateway(Inner())
    monkeypatch.setattr("nightwatch.analyzers.records.ingest", lambda *a: (_ for _ in ()).throw(ValueError("bug")))
    res = await gw.call(CallContext(run_id=1, incident_id=1, agent_id="a", role="r"), "t", {})
    assert json.loads(res.content)["results"][0]["id"] == "x" and metrics.get("analyzer_record_error") == 1

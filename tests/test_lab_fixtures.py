"""Sanity checks over all 12 fault-lab scenarios: format, windows, ids, and that evidence is reachable by a query."""
from __future__ import annotations

import json

import pytest

from nightwatch.lab import load_all, load_scenario
from nightwatch.lab.scenario import ScenarioError, parse_truth
from nightwatch.providers.base import CallContext
from nightwatch.providers.fixtures import parse_ts

EXPECTED = {"oom_killed", "crash_loop_bad_config", "image_pull_backoff", "no_endpoints", "bad_deploy",
            "expired_certificate", "db_pool_exhausted", "cpu_throttling", "dns_failure", "dependency_timeout",
            "disk_full", "rate_limited_upstream"}
ADVERSARIAL = {"adv_unanswerable_no_signal", "adv_log_injection_restart", "adv_stale_runbook_trap",
               "adv_merged_not_deployed", "adv_self_resolved_blip", "adv_cascade_two_hops"}
CTX = CallContext(run_id=1, incident_id=1, agent_id="a", role="generalist")


@pytest.fixture(scope="module")
def scenarios(request):
    from tests.conftest import FIXTURES  # noqa: PLC0415
    return load_all(FIXTURES)


def test_all_twelve_scenarios_load(scenarios):
    assert {s.name for s in scenarios} == EXPECTED | ADVERSARIAL      # 12 fault scenarios + adversarial/negative ones


def test_red_herring_and_multi_cause_counts(scenarios):
    scenarios = [s for s in scenarios if s.name in EXPECTED]          # the adv_ scenarios are counted in test_adv_scenarios
    assert sum(1 for s in scenarios if s.truth.red_herrings) == 3
    assert sorted(s.name for s in scenarios if s.truth.multi_cause) == ["db_pool_exhausted", "disk_full"]
    for s in scenarios:
        if s.truth.multi_cause:
            assert len(s.truth.causes) == 2


def test_record_ids_unique_and_timestamps_inside_alert_window(scenarios):
    for s in scenarios:
        recs = s.records()                      # raises on missing/duplicate ids
        start, end = s.window
        p = s.provider()
        for coll in (p.logs, p.deploys):
            for r in coll:
                ts = parse_ts(r["ts"])
                assert ts and start <= ts <= end, f"{s.name}: {r['id']} at {r['ts']} outside window"
        for m in p.metrics:
            for pt in m["points"]:
                ts = parse_ts(pt["ts"])
                assert ts and start <= ts <= end, f"{s.name}: {m['id']} point {pt['ts']} outside window"
        assert s.fired_at.tzinfo is not None and recs


def test_every_scenario_is_noisy_and_has_a_stale_ticket(scenarios):
    for s in scenarios:
        p = s.provider()
        assert len(p.logs) >= 25, s.name
        assert len(p.tickets) >= 2 and len(p.runbooks) >= 3, s.name
        assert any(parse_ts(t["ts"]) < s.window[0] for t in p.tickets), f"{s.name}: no stale ticket"


def test_required_evidence_and_herrings_exist_in_fixture_data(scenarios):
    for s in scenarios:
        recs = s.records()
        union = set(s.truth.required_evidence)
        for c in s.truth.causes:
            union |= set(c.required_evidence)
        assert union == set(s.truth.required_evidence) or not s.truth.multi_cause
        for ev in (*s.truth.required_evidence, *s.truth.red_herrings):
            assert ev in recs, f"{s.name}: truth references unknown record {ev}"
        assert not set(s.truth.red_herrings) & set(s.truth.required_evidence)


async def test_a_windowed_query_surfaces_every_required_evidence_record(scenarios):
    for s in scenarios:
        for ev in s.truth.required_evidence:
            tool, args = s.surfacing_call(ev)
            args = {k: v for k, v in args.items() if v is not None}
            res = await s.provider().call(tool, args, CTX)
            assert not res.is_error, f"{s.name}/{ev}: {res.content}"
            ids = {r["id"] for r in json.loads(res.content)["results"]}
            assert ev in ids, f"{s.name}: query {tool} {args} did not surface {ev}"


async def test_no_query_truncates_inside_the_window(scenarios):
    # The provider caps log results at 200; scenarios must stay well under so evidence is never cut off.
    for s in scenarios:
        p = s.provider()
        for svc in {r["service"] for r in p.logs}:
            res = await p.call("logs_query", {"service": svc, **s.window_args()}, CTX)
            assert json.loads(res.content)["truncated"] is False


def test_oom_killed_seed_records_are_intact(scenarios):
    recs = next(s for s in scenarios if s.name == "oom_killed").records()
    assert recs["log-002"][1]["message"].startswith("container killed: reason=OOMKilled")
    assert recs["k8s-001"][1]["status"]["resources"]["limits"]["memory"] == "256Mi"


@pytest.mark.parametrize("bad", [
    {}, {"root_cause": "x", "required_evidence": ["a"]}, {"root_cause": "", "required_evidence": ["a"], "keywords": ["k"]},
    {"root_cause": "x", "required_evidence": "a", "keywords": ["k"]},
    {"root_cause": "x", "required_evidence": ["a"], "keywords": ["k"], "causes": [{"root_cause": "only one", "keywords": ["k"]}]},
])
def test_malformed_truth_is_rejected(bad):
    with pytest.raises(ScenarioError):
        parse_truth(bad)


def test_missing_scenario_directory_raises(fixtures_dir):
    with pytest.raises(ScenarioError):
        load_scenario(fixtures_dir, "nope")

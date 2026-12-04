"""Deterministic timeline verifier: objections come only from facts about the hypothesis' own citations."""
from __future__ import annotations

import json

from test_analyzers_kubernetes import records

from nightwatch.analyzers import Records, ingest
from nightwatch.verify import timeline_check
from nightwatch.verify.models import combine


def rec_of(**buckets) -> Records:
    caps = {"logs": "logs", "metrics": "metrics", "k8s": "runtime_state", "changes": "change_history"}
    r = Records()
    for bucket, rows in buckets.items():
        ingest(r, json.dumps({"results": rows}), caps[bucket])
    return r


CHANGE = {"id": "deploy-1", "service": "api", "ts": "2026-03-01T10:00:00Z", "kind": "deploy", "sha": "abc",
          "deployed": True, "summary": "ship it"}
ERR = {"id": "log-1", "service": "api", "ts": "2026-03-01T10:05:00Z", "level": "error", "message": "boom"}
METRIC = {"id": "m-1", "metric": "errors", "service": "api", "points": [{"ts": "2026-03-01T10:06:00Z", "value": 1}]}


def codes(objs: list[str]) -> set[str]:
    return {o.split(":", 1)[0] for o in objs}


def test_consistent_hypothesis_has_no_objection():
    objs, n = timeline_check("deploy abc broke api", ["deploy-1", "log-1", "m-1"],
                             rec_of(changes=[CHANGE], logs=[ERR], metrics=[METRIC]),
                             alert_time="2026-03-01T10:10:00Z", services=["api"])
    assert objs == [] and n == 3


def test_change_after_the_alert_is_effect_before_cause():
    late = {**CHANGE, "ts": "2026-03-01T10:20:00Z"}
    objs, _ = timeline_check("deploy broke api", ["deploy-1", "log-1"], rec_of(changes=[late], logs=[ERR]),
                             alert_time="2026-03-01T10:10:00Z")
    assert codes(objs) == {"effect_before_cause"} and "after the alert fired" in objs[0]


def test_change_after_first_error_of_same_service_is_effect_before_cause():
    late = {**CHANGE, "ts": "2026-03-01T10:07:00Z"}
    objs, _ = timeline_check("deploy broke api", ["deploy-1", "log-1"], rec_of(changes=[late], logs=[ERR]))
    assert codes(objs) == {"effect_before_cause"} and "log-1" in objs[0]


def test_cross_service_timing_is_not_judged():
    other = {**ERR, "service": "worker", "ts": "2026-03-01T09:00:00Z"}
    objs, _ = timeline_check("deploy broke api", ["deploy-1", "log-1"], rec_of(changes=[CHANGE], logs=[other]))
    assert "effect_before_cause" not in codes(objs)


def test_merged_not_deployed_only_when_the_statement_claims_a_deploy():
    merged = {**CHANGE, "kind": "merge", "deployed": False}
    r = rec_of(changes=[merged], logs=[ERR])
    assert "merged_not_deployed" in codes(timeline_check("the rollout of abc broke api", ["deploy-1", "log-1"], r)[0])
    assert "merged_not_deployed" not in codes(timeline_check("merged code abc has a latent bug", ["deploy-1", "log-1"], r)[0])


def test_uncovered_alert_service_and_single_source():
    objs, _ = timeline_check("errors in api", ["log-1"], rec_of(logs=[ERR]), services=["api", "checkout-web"])
    assert codes(objs) == {"uncovered_alert_services", "single_source"} and "checkout-web" in objs[0]


def test_nothing_to_check_says_nothing():
    assert timeline_check("x", ["ghost-1"], rec_of(logs=[ERR])) == ([], 0)
    assert timeline_check("x", [], Records()) == ([], 0)


def test_real_fixture_merged_not_deployed_red_herring():
    r = records("bad_deploy")
    objs, _ = timeline_check("the jackson upgrade deploy c4d88e1 broke pricing", ["deploy-001", "log-007"], r,
                             alert_time="2026-03-12T11:15:00Z", services=["pricing-api"])
    assert "merged_not_deployed" in codes(objs)
    good, _ = timeline_check("deploy 9f3e21c introduced a NullPointerException", ["deploy-002", "log-002", "metric-5xx-001"],
                             r, alert_time="2026-03-12T11:15:00Z", services=["pricing-api"])
    assert good == []


def test_combine_takes_the_most_damaging_verdict():
    assert combine(["holds", "weakened"]) == "weakened"
    assert combine(["weakened", "refuted", "holds"]) == "refuted"
    assert combine(["holds", "unverified"]) == "unverified"
    assert combine(["holds"]) == "holds" and combine([]) == "unverified"

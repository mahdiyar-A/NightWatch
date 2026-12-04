"""Machine-readable lab results: schema, pass@1 / pass^k arithmetic over mixed runs, nulls instead of invented numbers."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from nightwatch.lab import Investigation, grade, load_scenario, render_results_md, run_lab, write_results_json
from nightwatch.lab.results import build_meta, results_dict, scenario_stats, totals
from nightwatch.lab.runner import LabRow

GOOD = "The checkout-api container was OOMKilled: its 256Mi memory limit is too low (out of memory)."
CITES = ["log-002", "k8s-001", "metric-mem-001"]
TOOLS = ["logs_query", "metrics_query", "k8s_get"]


@pytest.fixture
def sc(fixtures_dir):
    return load_scenario(fixtures_dir, "oom_killed")


def row(sc, run, ok=True, *, confidence="moderate", usage=(10, 5), cost=None, runtime=1.0, error=False):
    if error:
        return LabRow(sc.name, run, None, runtime, error="RuntimeError: boom", tier=sc.truth.tier)
    g = grade(sc, GOOD if ok else "network issues", CITES if ok else [], TOOLS, {"input_tokens": usage[0], "output_tokens": usage[1]},
              confidence=confidence)
    g.cost_usd = cost
    return LabRow(sc.name, run, g, runtime, tier=sc.truth.tier)


def test_pass_at_1_and_pass_hat_k_over_mixed_runs(sc):
    rows = [row(sc, 1), row(sc, 2, ok=False, confidence="weak"), row(sc, 3)]
    st = scenario_stats(rows)
    assert (st["runs"], st["passed"]) == (3, 2)
    assert st["pass_at_1"] == pytest.approx(2 / 3) and st["pass_hat_k"] == 0.0
    assert scenario_stats([row(sc, 1), row(sc, 2)])["pass_hat_k"] == 1.0
    assert scenario_stats([row(sc, 1, error=True)])["pass_at_1"] == 0.0


def test_medians_not_means(sc):
    rows = [row(sc, 1, runtime=1.0, usage=(10, 0)), row(sc, 2, runtime=100.0, usage=(1000, 0)), row(sc, 3, runtime=2.0, usage=(20, 0))]
    st = scenario_stats(rows)
    assert st["median_runtime_s"] == 2.0 and st["median_tokens"] == 20


def test_totals_pass_hat_k_is_the_share_of_scenarios_that_never_failed(fixtures_dir):
    a, b = load_scenario(fixtures_dir, "oom_killed"), load_scenario(fixtures_dir, "no_endpoints")
    rows = [row(a, 1), row(a, 2), LabRow(b.name, 1, grade(b, "x", [], []), 1.0), row(b, 2, error=True)]
    t = totals(rows)
    assert (t["passed"], t["runs"]) == (2, 4) and t["pass_at_1"] == 0.5 and t["pass_hat_k"] == 0.5
    assert totals([]) == {"passed": 0, "runs": 0, "pass_at_1": 0.0, "pass_hat_k": 0.0, "confidently_wrong": 0, "cost_usd": None}


def test_confidently_wrong_is_counted_per_scenario_and_in_totals(sc):
    rows = [row(sc, 1), row(sc, 2, ok=False, confidence="strong"), row(sc, 3, ok=False, confidence="weak")]
    assert scenario_stats(rows)["confidently_wrong"] == 1 and totals(rows)["confidently_wrong"] == 1


def test_json_schema(sc):
    rows = [row(sc, 1, cost=0.01), row(sc, 2, ok=False, confidence="strong", cost=0.02), row(sc, 3, error=True)]
    meta = build_meta("scripted", "scripted", "wire", 3, now=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    data = results_dict(rows, meta)
    assert data["schema_version"] == 1
    assert set(data["meta"]) == {"date_utc", "git_sha", "model", "mode", "transport", "runs"}
    assert data["meta"]["date_utc"] == "2026-01-02T03:04:05Z" and data["meta"]["transport"] == "wire"
    [s] = data["scenarios"]
    assert s["name"] == "oom_killed" and s["tier"] == "easy" and len(s["runs"]) == 3
    assert {"passed", "root_cause_ok", "evidence_missing", "coverage", "confidence", "calibration", "runtime_s",
            "input_tokens", "output_tokens", "cost_usd"} <= set(s["runs"][0])
    assert s["runs"][0]["passed"] is True and s["runs"][0]["evidence_missing"] == [] and s["runs"][0]["calibration"] == "ok"
    assert s["runs"][1]["calibration"] == "confidently_wrong" and s["runs"][1]["evidence_missing"] == CITES
    assert s["runs"][2]["error"].startswith("RuntimeError") and s["runs"][2]["confidence"] is None
    assert data["totals"] == {"passed": 1, "runs": 3, "pass_at_1": pytest.approx(1 / 3), "pass_hat_k": 0.0,
                              "confidently_wrong": 1, "cost_usd": 0.03}
    assert data["tiers"]["easy"]["runs"] == 3
    json.dumps(data)                                    # serialisable as is


def test_cost_is_null_without_a_price_not_zero(sc):
    data = results_dict([row(sc, 1)], build_meta("m", "real", "direct", 1))
    assert data["totals"]["cost_usd"] is None and data["scenarios"][0]["runs"][0]["cost_usd"] is None


def test_untiered_scenarios_group_under_unspecified(fixtures_dir):
    rows = [LabRow("x", 1, None, 0.1, error="e"), LabRow("y", 1, None, 0.1, error="e", tier="hard")]
    assert set(results_dict(rows, build_meta("m", "scripted", "direct", 1))["tiers"]) == {"hard", "unspecified"}


def test_invalid_mode_or_transport_is_rejected(sc):
    with pytest.raises(ValueError):
        results_dict([], {"mode": "simulated"})
    with pytest.raises(ValueError):
        results_dict([], {"mode": "real", "transport": "carrier-pigeon"})
    with pytest.raises(ValueError):
        render_results_md([], "m", "real", transport="carrier-pigeon")


def test_write_results_json_roundtrips_and_md_names_transport(sc, tmp_path):
    rows = [row(sc, 1)]
    path = write_results_json(tmp_path / "out" / "r.json", rows, build_meta("scripted", "scripted", "wire", 1))
    assert json.loads(path.read_text(encoding="utf-8"))["scenarios"][0]["runs"][0]["passed"] is True
    md = render_results_md(rows, "scripted", "scripted", transport="wire")
    assert "Transport: **wire**" in md and "pass^k" in md and "| oom_killed | 1/1 |" in md


async def test_run_lab_threads_v2_fields_end_to_end(sc):
    async def investigate(s):
        return Investigation(GOOD, CITES, TOOLS, {"input_tokens": 1, "output_tokens": 2}, "moderate", ["moderate"], 0.5)

    rows = await run_lab(investigate, [sc], runs=2)
    assert all(r.passed and r.tier == "easy" and r.grade.cost_usd == 0.5 and r.grade.confidence == "moderate" for r in rows)

    async def underclaims(s):
        return {"report_text": GOOD, "citations": CITES, "tool_calls": ["logs_query"], "confidence": "strong"}

    [r] = await run_lab(underclaims, [sc], runs=1, min_coverage=0.0)
    assert r.passed                                     # min_coverage is configurable through run_lab
    [r] = await run_lab(underclaims, [sc], runs=1)
    assert not r.passed and r.grade.coverage_missing == ["metrics", "runtime_state"]

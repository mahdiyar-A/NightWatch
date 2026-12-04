"""Regression gate: a drop in passes, a new confidently-wrong run, or lower coverage fails; equal results pass."""
from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from nightwatch.cli import app
from nightwatch.lab.compare import CompareError, compare, load_results


def run(passed=True, coverage=1.0, calibration="ok"):
    return {"passed": passed, "coverage": coverage, "calibration": calibration}


def results(**scenarios):
    return {"schema_version": 1, "meta": {}, "scenarios": [{"name": n, "runs": r} for n, r in scenarios.items()]}


BASE = results(a=[run(), run(), run()], b=[run(), run(), run(False)])


def statuses(c):
    return {d.scenario: d.status for d in c.deltas}


def test_equal_results_pass():
    c = compare(BASE, BASE)
    assert c.ok and statuses(c) == {"a": "ok", "b": "ok"} and "PASS" in c.markdown()


def test_improvement_is_reported_and_passes():
    better = results(a=[run(), run(), run()], b=[run(), run(), run()])
    c = compare(BASE, better)
    assert c.ok and statuses(c)["b"] == "improved"


def test_a_pass_count_drop_fails_and_names_the_scenario():
    worse = results(a=[run(), run(), run(False)], b=BASE["scenarios"][1]["runs"])
    c = compare(BASE, worse)
    assert not c.ok and statuses(c)["a"] == "regressed" and "passes fell 3/3 -> 2/3" in c.regressions[0].reasons[0]
    assert "FAIL" in c.markdown() and "| a | 3/3 | 2/3 | regressed |" in c.markdown()


def test_max_drop_tolerates_small_losses():
    worse = results(a=[run(), run(), run(False)], b=BASE["scenarios"][1]["runs"])
    assert compare(BASE, worse, max_drop=1).ok and not compare(BASE, worse, max_drop=0.5).ok


def test_a_new_confidently_wrong_run_fails_even_if_pass_count_holds():
    cur = results(a=[run(), run(), run()], b=[run(), run(), run(False, calibration="confidently_wrong")])
    c = compare(BASE, cur)
    assert not c.ok and "confidently wrong runs rose 0 -> 1" in c.regressions[0].reasons


def test_a_coverage_fall_fails():
    cur = results(a=[run(), run(), run(coverage=0.5)], b=BASE["scenarios"][1]["runs"])
    c = compare(BASE, cur)
    assert not c.ok and any("coverage fell" in r for r in c.regressions[0].reasons)


def test_different_repeat_counts_compare_as_rates():
    one_run = results(a=[run()], b=[run()])                  # 1/1 vs baseline 2/3: fine
    assert compare(BASE, one_run).ok
    failing = results(a=[run(False)], b=[run()])             # 0/1 vs 3/3: a drop
    assert not compare(BASE, failing).ok


def test_missing_scenarios_fail_unless_allowed_and_new_ones_never_do():
    cur = results(a=[run(), run(), run()], extra=[run()])
    c = compare(BASE, cur)
    assert not c.ok and statuses(c) == {"a": "ok", "b": "missing", "extra": "new"}
    assert compare(BASE, cur, allow_missing=True).ok


def test_load_results_rejects_garbage(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(CompareError):
        load_results(bad)
    with pytest.raises(CompareError):
        load_results(tmp_path / "missing.json")


def test_cli_exit_codes_and_step_summary(tmp_path, monkeypatch):
    base, ok, worse = (tmp_path / n for n in ("base.json", "ok.json", "worse.json"))
    base.write_text(json.dumps(BASE), encoding="utf-8")
    ok.write_text(json.dumps(BASE), encoding="utf-8")
    worse.write_text(json.dumps(results(a=[run(False)] * 3, b=BASE["scenarios"][1]["runs"])), encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    runner = CliRunner()
    assert runner.invoke(app, ["lab", "compare", "--baseline", str(base), "--current", str(ok)]).exit_code == 0
    r = runner.invoke(app, ["lab", "compare", "--baseline", str(base), "--current", str(worse)])
    assert r.exit_code == 1 and "regressed" in r.output
    assert runner.invoke(app, ["lab", "compare", "--baseline", str(base), "--current", str(tmp_path / "nope.json")]).exit_code == 2
    assert summary.read_text(encoding="utf-8").count("## Lab regression gate") == 2     # appended, once per comparison

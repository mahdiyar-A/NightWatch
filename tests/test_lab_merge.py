import json

from nightwatch.lab.merge import merge_runs, to_markdown


def _file(tmp_path, name, scenarios):
    p = tmp_path / name
    p.write_text(json.dumps({"schema_version": 1, "meta": {"mode": "real", "model": "m", "date_utc": "d-" + name, "git_sha": "abc"},
                             "scenarios": scenarios, "totals": {}, "tiers": {}}))
    return str(p)


def run(passed, error=None, **kw):
    return {"passed": passed, "root_cause_ok": passed, "evidence_missing": [], "coverage": 1.0, "calibration": "ok",
            "runtime_s": 10.0, "input_tokens": 5, "output_tokens": 5, "error": error, **kw}


def test_ungraded_attempts_are_counted_apart_and_never_hidden(tmp_path):
    a = _file(tmp_path, "a", [{"name": "x", "tier": "easy", "runs": [run(True)]}])
    b = _file(tmp_path, "b", [{"name": "x", "tier": "easy", "runs": [run(False, error="RuntimeError: quota")]},
                              {"name": "y", "tier": "hard", "runs": [run(False, evidence_missing=["log-1"], root_cause_ok=True)]}])
    m = merge_runs([a, b])
    assert m["totals"]["attempts"] == 3 and m["totals"]["graded"] == 2 and m["totals"]["ungraded"] == 1
    assert m["totals"]["passed"] == 1 and m["totals"]["pass_at_1"] == 0.5
    x = next(s for s in m["scenarios"] if s["name"] == "x")
    assert x["attempts"] == 2 and x["graded"] == 1 and x["pass_at_1"] == 1.0
    md = to_markdown(m)
    assert "not graded: 1** (provider: 1, time limit: 0, stalled: 0, other: 0)" in md and "RuntimeError: quota" in md and "log-1" in md


def test_ungraded_attempts_are_classified_only_by_recorded_markers():
    from nightwatch.lab.merge import failure_kind
    assert failure_kind(None) is None
    assert failure_kind("RuntimeError: investigation ended unfinished (reason: error): LLMError: 429 quota exceeded") == "provider"
    assert failure_kind("RuntimeError: investigation ended unfinished (reason: time_limit)") == "time_limit"
    assert failure_kind("timeout: ") == "time_limit"
    assert failure_kind("RuntimeError: investigation ended unfinished (reason: stalled)") == "stalled"
    # No recorded cause: it is not assumed to be a quota problem.
    assert failure_kind("RuntimeError: investigation ended unfinished") == "other"

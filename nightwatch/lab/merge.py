"""Merge several real-model lab runs into one published result set.

Free-tier models rest for minutes or hours, so a full lab is run in slices over time. This combines the slices
without hiding anything: every attempt is kept, an attempt that never reached grading (a quota or provider error)
is counted separately from a graded failure, and the headline rates are computed over graded attempts only, with
the ungraded count printed beside them.
"""
from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any


_PROVIDER_MARKS = ("429", "rate limit", "rate_limit", "ratelimit", "quota", "resource_exhausted", "overloaded",
                   "503", "502", "provider", "llmerror", "apistatuserror", "apiconnectionerror")


def failure_kind(error: str | None) -> str | None:
    """Why an attempt never reached grading: `provider` (quota, rate limit or an API error from the model service),
    `time_limit`, `stalled`, or `other`. Only a recorded marker counts; anything unrecognised stays `other`, so a
    stall is never passed off as a quota problem."""
    if not error:
        return None
    e = error.lower()
    if any(m in e for m in _PROVIDER_MARKS):
        return "provider"
    if "time_limit" in e or e.startswith("timeout"):
        return "time_limit"
    if "stalled" in e:
        return "stalled"
    return "other"


def merge_runs(paths: list[str]) -> dict[str, Any]:
    per: dict[str, dict[str, Any]] = {}
    metas = []
    for p in paths:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        metas.append(d["meta"])
        for s in d["scenarios"]:
            e = per.setdefault(s["name"], {"name": s["name"], "tier": s.get("tier"), "runs": []})
            for r in s["runs"]:
                e["runs"].append({**r, "source_date": d["meta"].get("date_utc"), "source_sha": d["meta"].get("git_sha")})
    scenarios = []
    for e in per.values():
        graded = [r for r in e["runs"] if not r.get("error")]
        for r in e["runs"]:
            r["failure_kind"] = failure_kind(r.get("error"))
        e.update(
            attempts=len(e["runs"]), graded=len(graded), ungraded=len(e["runs"]) - len(graded),
            pass_at_1=(sum(bool(r["passed"]) for r in graded) / len(graded)) if graded else None,
            pass_hat_k=(all(r["passed"] for r in graded)) if graded else None,
            median_runtime_s=statistics.median([r["runtime_s"] for r in graded]) if graded else None,
            median_tokens=statistics.median([(r.get("input_tokens") or 0) + (r.get("output_tokens") or 0) for r in graded]) if graded else None,
            coverage=statistics.mean([r["coverage"] for r in graded if r.get("coverage") is not None]) if graded else None,
            confidently_wrong=sum(1 for r in graded if r.get("calibration") == "confidently_wrong"))
        scenarios.append(e)
    scenarios.sort(key=lambda s: s["name"])
    graded_runs = [r for s in scenarios for r in s["runs"] if not r.get("error")]
    totals = {"attempts": sum(s["attempts"] for s in scenarios), "graded": len(graded_runs),
              "ungraded": sum(s["ungraded"] for s in scenarios),
              "ungraded_by_kind": {k: sum(1 for s in scenarios for r in s["runs"] if r["failure_kind"] == k)
                                   for k in ("provider", "time_limit", "stalled", "other")},
              "passed": sum(bool(r["passed"]) for r in graded_runs),
              "pass_at_1": (sum(bool(r["passed"]) for r in graded_runs) / len(graded_runs)) if graded_runs else None,
              "root_cause_found": sum(bool(r.get("root_cause_ok")) for r in graded_runs),
              "confidently_wrong": sum(s["confidently_wrong"] for s in scenarios)}
    return {"schema_version": 1, "meta": {"mode": "real", "model": metas[0].get("model") if metas else None,
                                          "dates_utc": sorted({m.get("date_utc") for m in metas}),
                                          "git_shas": sorted({m.get("git_sha") for m in metas if m.get("git_sha")}),
                                          "sources": len(paths)},
            "scenarios": scenarios, "totals": totals}


def to_markdown(m: dict[str, Any]) -> str:
    t = m["totals"]
    rate = f"{t['pass_at_1']:.2f}" if t["pass_at_1"] is not None else "n/a"
    lines = ["# Fault lab results: real open-weight models", "",
             "- Mode: **real** (live API calls to free-tier open models through the capability router)",
             f"- Model fleet: `{m['meta']['model']}`; runs dated {', '.join(d for d in m['meta']['dates_utc'] if d)}",
             f"- Attempts: {t['attempts']}; graded: {t['graded']}; **not graded: {t['ungraded']}** ("
             + ", ".join(f"{k.replace('_', ' ')}: {n}" for k, n in t.get("ungraded_by_kind", {}).items()) + ")",
             f"- Graded pass rate (root cause found AND all required evidence cited, strict): {t['passed']}/{t['graded']} = {rate}; "
             f"root cause found in {t['root_cause_found']}/{t['graded']} graded attempts; confidently wrong: {t['confidently_wrong']}",
             "- These are the lab's own scenarios and grader. Free-tier rate limits mean this is a small sample, not a benchmark.",
             "", "| Scenario | Tier | Graded | Passed | Root cause | Missing evidence / error | Median runtime (s) |", "|---|---|---|---|---|---|---|"]
    for s in m["scenarios"]:
        for r in s["runs"]:
            note = (f"[{r.get('failure_kind')}] {r['error']}" if r.get("error")
                    else (", ".join(r.get("evidence_missing") or []) or "-"))
            graded = "no" if r.get("error") else "yes"
            lines.append(f"| {s['name']} | {s.get('tier') or '-'} | {graded} | {'yes' if r.get('passed') else 'no'} | "
                         f"{'-' if r.get('error') else ('yes' if r.get('root_cause_ok') else 'no')} | {str(note)[:90]} | "
                         f"{'-' if r.get('error') else round(r['runtime_s'])} |")
    return "\n".join(lines) + "\n"


def write(paths: list[str], out_json: str, out_md: str) -> dict[str, Any]:
    m = merge_runs(paths)
    Path(out_json).write_text(json.dumps(m, indent=2), encoding="utf-8")
    Path(out_md).write_text(to_markdown(m), encoding="utf-8")
    return m

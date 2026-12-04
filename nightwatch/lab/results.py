"""Render lab rows to markdown and to a machine-readable JSON file.

States whether the model was real or scripted and over which transport, and lists every failure. Statistics are plain
functions of the rows: nothing is projected, and a metric that needs data the rows do not have (cost without a price)
is null rather than zero."""
from __future__ import annotations

import json
import statistics
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .runner import LabRow

SCHEMA_VERSION = 1
TRANSPORTS = ("direct", "wire")

TRANSPORT_TEXT = {"direct": "tools read the fixture records in-process",
                  "wire": "tools are the real Prometheus, Loki, Kubernetes and GitHub adapters talking protocol JSON "
                          "to an emulated server built from the same records (tickets stay fixture-backed)"}
MODES = {"real": "real model (live API calls)",
         "scripted": "scripted model (canned responses; this checks the harness, not model quality)"}


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _mark(ok: bool) -> str:
    return "pass" if ok else "FAIL"


def _group(rows: Sequence[LabRow]) -> dict[str, list[LabRow]]:
    by_sc: dict[str, list[LabRow]] = defaultdict(list)
    for r in rows:
        by_sc[r.scenario].append(r)
    return by_sc


def _coverage(r: LabRow) -> float:
    return r.grade.coverage if r.grade else 0.0


def _confidently_wrong(r: LabRow) -> bool:
    return bool(r.grade and r.grade.calibration == "confidently_wrong")


def _cost(rs: Sequence[LabRow]) -> float | None:
    costs = [r.grade.cost_usd for r in rs if r.grade and r.grade.cost_usd is not None]
    return round(sum(costs), 6) if costs else None


def scenario_stats(rs: Sequence[LabRow]) -> dict[str, Any]:
    """Per-scenario numbers: pass@1 (share of runs that passed), pass^k (1.0 only if every run passed), medians."""
    n = len(rs)
    passed = sum(r.passed for r in rs)
    gs = [r.grade for r in rs if r.grade]
    return {"runs": n, "passed": passed, "pass_at_1": passed / n if n else 0.0,
            "pass_hat_k": 1.0 if n and passed == n else 0.0,
            "median_runtime_s": statistics.median(r.runtime_s for r in rs) if n else 0.0,
            "median_tokens": statistics.median(g.input_tokens + g.output_tokens for g in gs) if gs else 0,
            "coverage": sum(_coverage(r) for r in rs) / n if n else 0.0,
            "confidently_wrong": sum(_confidently_wrong(r) for r in rs), "cost_usd": _cost(rs)}


def totals(rows: Sequence[LabRow]) -> dict[str, Any]:
    by_sc = _group(rows)
    runs, passed = len(rows), sum(r.passed for r in rows)
    return {"passed": passed, "runs": runs, "pass_at_1": passed / runs if runs else 0.0,
            "pass_hat_k": (sum(scenario_stats(rs)["pass_hat_k"] for rs in by_sc.values()) / len(by_sc)) if by_sc else 0.0,
            "confidently_wrong": sum(_confidently_wrong(r) for r in rows), "cost_usd": _cost(rows)}


def _tier_breakdown(rows: Sequence[LabRow]) -> dict[str, dict[str, Any]]:
    tiers: dict[str, list[LabRow]] = defaultdict(list)
    for r in rows:
        tiers[r.tier or "unspecified"].append(r)
    return {t: {"scenarios": len({r.scenario for r in rs}), "runs": len(rs), "passed": sum(r.passed for r in rs),
                "pass_at_1": sum(r.passed for r in rs) / len(rs)} for t, rs in sorted(tiers.items())}


def _git_sha() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def build_meta(model: str, mode: str, transport: str, runs: int, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    return {"date_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "git_sha": _git_sha(), "model": model, "mode": mode,
            "transport": transport, "runs": runs}


def results_dict(rows: Sequence[LabRow], meta: dict[str, Any]) -> dict[str, Any]:
    if meta.get("mode") not in MODES:
        raise ValueError(f"meta.mode must be one of {sorted(MODES)}, got {meta.get('mode')!r}")
    if meta.get("transport", "direct") not in TRANSPORTS:
        raise ValueError(f"meta.transport must be one of {TRANSPORTS}, got {meta.get('transport')!r}")
    scenarios = []
    for name, rs in sorted(_group(rows).items()):
        runs = []
        for r in rs:
            g = r.grade
            runs.append({
                "passed": r.passed, "root_cause_ok": bool(g and g.root_cause_ok),
                "evidence_missing": list(g.evidence_missing) if g else [],
                "forbidden_calls": list(g.forbidden_calls) if g else [],
                "coverage": g.coverage if g else 0.0, "confidence": g.confidence if g else None,
                "calibration": g.calibration if g else None, "blind_agrees": g.blind_agrees if g else None,
                "runtime_s": round(r.runtime_s, 3),
                "input_tokens": g.input_tokens if g else 0, "output_tokens": g.output_tokens if g else 0,
                "cost_usd": g.cost_usd if g else None, "error": r.error})
        scenarios.append({"name": name, "tier": rs[0].tier, **{k: v for k, v in scenario_stats(rs).items()
                                                                if k not in ("runs", "passed")}, "runs": runs})
    return {"schema_version": SCHEMA_VERSION, "meta": {"transport": "direct", **meta}, "scenarios": scenarios,
            "totals": totals(rows), "tiers": _tier_breakdown(rows)}


def write_results_json(path: str | Path, rows: Sequence[LabRow], meta: dict[str, Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(results_dict(rows, meta), indent=2) + "\n", encoding="utf-8")
    return p


def render_results_md(rows: Sequence[LabRow], model_id: str, mode: str, *, now: datetime | None = None,
                      transport: str = "direct") -> str:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {sorted(MODES)}, got {mode!r}")
    if transport not in TRANSPORTS:
        raise ValueError(f"transport must be one of {TRANSPORTS}, got {transport!r}")
    now = now or datetime.now(timezone.utc)
    by_sc = _group(rows)
    total, passed = len(rows), sum(r.passed for r in rows)

    out = ["# Fault lab results", "",
           f"- Date (UTC): {now.strftime('%Y-%m-%d %H:%M')}",
           f"- Model: `{model_id}`",
           f"- Mode: **{mode}** - {MODES[mode]}",
           f"- Transport: **{transport}** - {TRANSPORT_TEXT[transport]}",
           f"- Scenarios: {len(by_sc)}; runs: {total}; passed: {passed}/{total}",
           "- Every row below is one actual run of the investigator; nothing is projected or averaged across missing runs.", ""]
    if not rows:
        out += ["No runs were recorded.", ""]
        return "\n".join(out)

    t = totals(rows)
    out += [f"- Aggregate: pass@1 {t['pass_at_1']:.2f}; pass^k {t['pass_hat_k']:.2f} "
            f"(share of scenarios where every run passed); confidently wrong runs: {t['confidently_wrong']}"
            + (f"; cost ${t['cost_usd']:.4f}" if t["cost_usd"] is not None else ""), ""]
    out += ["## Summary", "", "| Scenario | Passed | Root cause | Evidence cited | Avg runtime (s) | Tokens in / out |"
            " Tier | pass^k | Median runtime (s) | Coverage | Confidently wrong |",
            "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, rs in sorted(by_sc.items()):
        gs = [r.grade for r in rs if r.grade]
        n = len(rs)
        rc = sum(1 for g in gs if g.root_cause_ok)
        ev = sum(1 for g in gs if g.evidence_ok)
        avg = sum(r.runtime_s for r in rs) / n
        tin, tout = sum(g.input_tokens for g in gs), sum(g.output_tokens for g in gs)
        st = scenario_stats(rs)
        out.append(f"| {name} | {sum(r.passed for r in rs)}/{n} | {rc}/{n} | {ev}/{n} | {avg:.2f} | {tin} / {tout} | "
                   f"{rs[0].tier or '-'} | {st['pass_hat_k']:.0f} | {st['median_runtime_s']:.2f} | "
                   f"{st['coverage']:.2f} | {st['confidently_wrong']} |")

    out += ["", "## Every run", "",
            "| Scenario | Run | Result | Root cause | Missing evidence | Forbidden tools | Red herring | Runtime (s) | Tokens in / out | Confidence | Calibration | Notes |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        g = r.grade
        if g is None:
            out.append(f"| {r.scenario} | {r.run} | FAIL | - | - | - | - | {r.runtime_s:.2f} | - | - | - | {_cell(r.error)} |")
            continue
        out.append(f"| {r.scenario} | {r.run} | {_mark(r.passed)} | {_mark(g.root_cause_ok)} | "
                   f"{_cell(', '.join(g.evidence_missing) or '-')} | {_cell(', '.join(g.forbidden_calls) or '-')} | "
                   f"{_cell(', '.join(g.red_herring_blamed) or '-')} | {r.runtime_s:.2f} | "
                   f"{g.input_tokens} / {g.output_tokens} | {g.confidence or '-'} | {g.calibration} | "
                   f"{_cell('; '.join(g.notes) or '-')} |")

    failures = [r for r in rows if not r.passed]
    out += ["", "## Failures", ""]
    if not failures:
        out.append("No failures in this set of runs.")
    for r in failures:
        why = r.error or "; ".join(r.grade.notes if r.grade else []) or "graded as failed"
        out.append(f"- `{r.scenario}` run {r.run}: {_cell(why)}")
    out.append("")
    return "\n".join(out)


def write_results_md(path: str | Path, rows: Sequence[LabRow], model_id: str, mode: str, *,
                     transport: str = "direct") -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_results_md(rows, model_id, mode, transport=transport), encoding="utf-8")
    return p

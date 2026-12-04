"""Render lab rows to markdown. States whether the model was real or scripted, and lists every failure."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .runner import LabRow

MODES = {"real": "real model (live API calls)",
         "scripted": "scripted model (canned responses; this checks the harness, not model quality)"}


def _cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _mark(ok: bool) -> str:
    return "pass" if ok else "FAIL"


def render_results_md(rows: Sequence[LabRow], model_id: str, mode: str, *, now: datetime | None = None) -> str:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {sorted(MODES)}, got {mode!r}")
    now = now or datetime.now(timezone.utc)
    by_sc: dict[str, list[LabRow]] = defaultdict(list)
    for r in rows:
        by_sc[r.scenario].append(r)
    total, passed = len(rows), sum(r.passed for r in rows)

    out = ["# Fault lab results", "",
           f"- Date (UTC): {now.strftime('%Y-%m-%d %H:%M')}",
           f"- Model: `{model_id}`",
           f"- Mode: **{mode}** - {MODES[mode]}",
           f"- Scenarios: {len(by_sc)}; runs: {total}; passed: {passed}/{total}",
           "- Every row below is one actual run of the investigator; nothing is projected or averaged across missing runs.", ""]
    if not rows:
        out += ["No runs were recorded.", ""]
        return "\n".join(out)

    out += ["## Summary", "", "| Scenario | Passed | Root cause | Evidence cited | Avg runtime (s) | Tokens in / out |",
            "|---|---|---|---|---|---|"]
    for name, rs in sorted(by_sc.items()):
        gs = [r.grade for r in rs if r.grade]
        n = len(rs)
        rc = sum(1 for g in gs if g.root_cause_ok)
        ev = sum(1 for g in gs if g.evidence_ok)
        avg = sum(r.runtime_s for r in rs) / n
        tin, tout = sum(g.input_tokens for g in gs), sum(g.output_tokens for g in gs)
        out.append(f"| {name} | {sum(r.passed for r in rs)}/{n} | {rc}/{n} | {ev}/{n} | {avg:.2f} | {tin} / {tout} |")

    out += ["", "## Every run", "",
            "| Scenario | Run | Result | Root cause | Missing evidence | Forbidden tools | Red herring | Runtime (s) | Tokens in / out | Notes |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        g = r.grade
        if g is None:
            out.append(f"| {r.scenario} | {r.run} | FAIL | - | - | - | - | {r.runtime_s:.2f} | - | {_cell(r.error)} |")
            continue
        out.append(f"| {r.scenario} | {r.run} | {_mark(r.passed)} | {_mark(g.root_cause_ok)} | "
                   f"{_cell(', '.join(g.evidence_missing) or '-')} | {_cell(', '.join(g.forbidden_calls) or '-')} | "
                   f"{_cell(', '.join(g.red_herring_blamed) or '-')} | {r.runtime_s:.2f} | "
                   f"{g.input_tokens} / {g.output_tokens} | {_cell('; '.join(g.notes) or '-')} |")

    failures = [r for r in rows if not r.passed]
    out += ["", "## Failures", ""]
    if not failures:
        out.append("No failures in this set of runs.")
    for r in failures:
        why = r.error or "; ".join(r.grade.notes if r.grade else []) or "graded as failed"
        out.append(f"- `{r.scenario}` run {r.run}: {_cell(why)}")
    out.append("")
    return "\n".join(out)


def write_results_md(path: str | Path, rows: Sequence[LabRow], model_id: str, mode: str) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_results_md(rows, model_id, mode), encoding="utf-8")
    return p

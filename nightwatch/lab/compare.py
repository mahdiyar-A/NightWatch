"""Regression gate: compare two machine-readable lab results (see `results.results_dict`).

A change fails the gate when, for any scenario present in the baseline, it passes fewer runs, produces more
confidently-wrong runs, or touches fewer of the expected sources (mean coverage falls). Scenarios new in the current
file are reported but never fail the gate; scenarios missing from it fail unless `allow_missing` (a filtered run).
Runs are compared as rates when the two files used a different number of repeats, so a 1-run smoke check can be
gated against a 3-run baseline without false alarms."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EPS = 1e-9


class CompareError(ValueError):
    """A results file is unreadable or not schema version 1."""


@dataclass
class Delta:
    scenario: str
    baseline: str
    current: str
    status: str                 # ok | improved | regressed | missing | new
    reasons: list[str] = field(default_factory=list)


@dataclass
class Comparison:
    deltas: list[Delta]

    @property
    def regressions(self) -> list[Delta]:
        return [d for d in self.deltas if d.status in ("regressed", "missing")]

    @property
    def ok(self) -> bool:
        return not self.regressions

    def markdown(self) -> str:
        out = ["## Lab regression gate", "",
               f"**{'PASS' if self.ok else 'FAIL'}** - {len(self.regressions)} regression(s) across {len(self.deltas)} scenario(s)", "",
               "| Scenario | Baseline | Current | Status | Why |", "|---|---|---|---|---|"]
        out += [f"| {d.scenario} | {d.baseline} | {d.current} | {d.status} | {'; '.join(d.reasons) or '-'} |"
                for d in self.deltas]
        return "\n".join(out) + "\n"


def load_results(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CompareError(f"cannot read results file {path}: {e}") from e
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("scenarios"), list):
        raise CompareError(f"{path} is not a lab results file (schema_version 1)")
    return data


def _numbers(scenario: dict[str, Any]) -> tuple[int, int, float, int]:
    runs = scenario.get("runs") or []
    n = len(runs)
    passed = sum(1 for r in runs if r.get("passed"))
    coverage = sum(float(r.get("coverage") or 0.0) for r in runs) / n if n else 0.0
    wrong = sum(1 for r in runs if r.get("calibration") == "confidently_wrong")
    return n, passed, coverage, wrong


def compare(baseline: dict[str, Any], current: dict[str, Any], *, max_drop: float = 0,
            allow_missing: bool = False) -> Comparison:
    base = {s["name"]: s for s in baseline["scenarios"]}
    cur = {s["name"]: s for s in current["scenarios"]}
    deltas: list[Delta] = []
    for name in sorted(base):
        bn, bp, bc, bw = _numbers(base[name])
        label_b = f"{bp}/{bn}"
        if name not in cur:
            deltas.append(Delta(name, label_b, "-", "ok" if allow_missing else "missing",
                                ["not run in the current results"]))
            continue
        cn, cp, cc, cw = _numbers(cur[name])
        reasons: list[str] = []
        # Pass-count drop expressed in current-sized runs, so differing repeat counts compare fairly.
        drop = (bp / bn * cn - cp) if bn and cn else 0.0
        if drop > max_drop + EPS:
            reasons.append(f"passes fell {bp}/{bn} -> {cp}/{cn}")
        if cw > bw:
            reasons.append(f"confidently wrong runs rose {bw} -> {cw}")
        if cc < bc - EPS:
            reasons.append(f"coverage fell {bc:.2f} -> {cc:.2f}")
        better = cn and bn and (cp / cn > bp / bn + EPS) and not reasons
        deltas.append(Delta(name, label_b, f"{cp}/{cn}", "regressed" if reasons else "improved" if better else "ok", reasons))
    for name in sorted(set(cur) - set(base)):
        cn, cp, _cc, _cw = _numbers(cur[name])
        deltas.append(Delta(name, "-", f"{cp}/{cn}", "new", ["not in the baseline"]))
    return Comparison(deltas)


def write_step_summary(comparison: Comparison) -> bool:
    """Append the delta table to the GitHub Actions job summary when running there."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return False
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(comparison.markdown())
    return True

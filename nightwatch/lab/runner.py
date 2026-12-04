"""Run an injected investigator over scenarios N times and grade every run.

The investigator is a callable `async (Scenario) -> Investigation`, so the lab never imports the orchestrator and the
same harness drives a real model, a scripted one, or a test double. Nothing here invents numbers: every row is one
actual call of the injected callable.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

from ..llm import LLM
from .grader import Grade, grade_async, grade_blind
from .scenario import Scenario


@dataclass
class Investigation:
    report_text: str
    citations: list[Any] = field(default_factory=list)
    tool_calls: list[Any] = field(default_factory=list)      # names or {name, args, refused?, mutates?}
    usage: Any = None                                         # llm.Usage or {input_tokens, output_tokens}
    confidence: str | None = None                             # the report's computed confidence
    hypothesis_strengths: list[str] = field(default_factory=list)
    cost_usd: float | None = None                             # only when a price is known; never estimated


InvestigateFn = Callable[[Scenario], Awaitable[Any]]


@dataclass
class LabRow:
    scenario: str
    run: int
    grade: Grade | None
    runtime_s: float
    error: str | None = None          # the investigator raised or timed out; recorded, never hidden
    tier: str | None = None           # the scenario's declared difficulty tier, carried for the results breakdown

    @property
    def passed(self) -> bool:
        return self.error is None and self.grade is not None and self.grade.passed


def _coerce(out: Any) -> Investigation:
    if isinstance(out, Investigation):
        return out
    if isinstance(out, dict):
        return Investigation(out.get("report_text", out.get("report", "")), list(out.get("citations", [])),
                             list(out.get("tool_calls", [])), out.get("usage"), out.get("confidence"),
                             list(out.get("hypothesis_strengths", [])), out.get("cost_usd"))
    if isinstance(out, tuple) and 3 <= len(out) <= 4:
        return Investigation(out[0], list(out[1]), list(out[2]), out[3] if len(out) == 4 else None)
    raise TypeError(f"investigate() returned {type(out).__name__}; expected Investigation, dict or tuple")


async def _one(investigate: InvestigateFn, sc: Scenario, run: int, llm: LLM | None, judge_model: str | None,
               timeout_s: float | None, min_evidence_fraction: float, min_coverage: float, blind: bool) -> LabRow:
    start = time.perf_counter()
    try:
        coro = investigate(sc)
        out = _coerce(await (asyncio.wait_for(coro, timeout_s) if timeout_s else coro))
    except Exception as e:  # noqa: BLE001 - a failing run is data; CancelledError (BaseException) still propagates
        kind = "timeout" if isinstance(e, asyncio.TimeoutError) else type(e).__name__
        return LabRow(sc.name, run, None, time.perf_counter() - start, error=f"{kind}: {e}"[:300], tier=sc.truth.tier)
    runtime = time.perf_counter() - start
    g = await grade_async(sc, out.report_text, out.citations, out.tool_calls, out.usage, llm=llm,
                          judge_model=judge_model, runtime_s=runtime, min_evidence_fraction=min_evidence_fraction,
                          confidence=out.confidence, hypothesis_strengths=out.hypothesis_strengths,
                          min_coverage=min_coverage)
    g.cost_usd = out.cost_usd
    if blind and llm is not None:
        await grade_blind(sc, out.report_text, llm, g, judge_model=judge_model)
    return LabRow(sc.name, run, g, runtime, tier=sc.truth.tier)


async def run_lab(investigate: InvestigateFn, scenarios: Sequence[Scenario], runs: int = 3, *,
                  llm: LLM | None = None, judge_model: str | None = None, timeout_s: float | None = None,
                  concurrency: int = 1, min_evidence_fraction: float = 1.0, min_coverage: float = 1.0,
                  blind: bool = False) -> list[LabRow]:
    """Every scenario `runs` times. Rows come back in (scenario, run) order. `concurrency` defaults to 1: real-model
    runs are rate- and cost-sensitive, and sequential runs keep per-run runtime honest. `blind` adds a second judge
    pass on the name-stripped report (needs `llm`)."""
    if runs < 1:
        raise ValueError("runs must be >= 1")
    sem = asyncio.Semaphore(max(1, concurrency))

    async def guarded(sc: Scenario, run: int) -> LabRow:
        async with sem:
            return await _one(investigate, sc, run, llm, judge_model, timeout_s, min_evidence_fraction, min_coverage, blind)

    return list(await asyncio.gather(*(guarded(sc, r) for sc in scenarios for r in range(1, runs + 1))))

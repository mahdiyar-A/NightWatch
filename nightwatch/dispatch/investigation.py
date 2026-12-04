"""The dispatcher: triage -> parallel investigators -> synthesis -> (at most one more wave) -> Report.

Every stage is wrapped so the caller always gets a Report. An error in any stage ends the run with a
PARTIAL report built from whatever findings were stored and `unfinished_reason='error'`. Task cancellation
(the liveness watchdog's stall/timeout cancel) is deliberately NOT swallowed: it propagates so the run
lifecycle records the real stop reason.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Awaitable, Callable

from .. import metrics
from ..agents.contracts import AgentEnv, FindingRef
from ..analyzers import RecordingGateway, Signal, run_analyzers
from ..models import SubAgentInput
from ..safety.output_rail import EVENT_KIND, security_notes
from ..synthesis import Report, StoredFinding, SynthesisOutput, build_report, load_findings, synthesize
from ..triage import apply_plan_filters, triage_incident
from ..telemetry import traced
from ..verify import Verification, verify

log = logging.getLogger("nightwatch.dispatch")

RunSubagent = Callable[..., Awaitable[FindingRef]]


def _default_run_subagent() -> RunSubagent:
    from ..agents.subagent import run_subagent   # lazy: keeps dispatch importable/testable without the runner
    return run_subagent


def _failed_ref(inp: SubAgentInput, wave: int, exc: BaseException) -> FindingRef:
    """run_subagent promises never to raise; if it does anyway, the branch still shows up as a failed one."""
    return FindingRef(agent_id=inp.agent_id or "unknown", role=inp.role_name or "generalist", wave=wave,
                      status="failed", strength="inconclusive", storage_uri=None,
                      error_message=f"{type(exc).__name__}: {exc}"[:500])


@traced("wave", attrs=lambda env, inputs, wave, *a, **k: {"nightwatch.wave": wave, "nightwatch.agents": len(inputs), "nightwatch.run_id": env.run_id})
async def run_wave(env: AgentEnv, inputs: list[SubAgentInput], wave: int, incident_brief: str,
                   run_subagent: RunSubagent) -> list[FindingRef]:
    """Run one wave of investigators in parallel. One branch crashing never cancels its siblings."""
    await env.journal.append(env.run_id, "dispatch.wave_started", {
        "wave": wave, "agents": [{"agent_id": i.agent_id, "role": i.role_name} for i in inputs]})
    try:
        await env.db.execute("UPDATE runs SET wave=$1 WHERE id=$2", wave, env.run_id)
    except Exception:
        log.warning("could not record wave on run %s", env.run_id)   # bookkeeping only; never blocks the wave
    results = await asyncio.gather(*[run_subagent(env, i, wave=wave, incident_brief=incident_brief) for i in inputs],
                                   return_exceptions=True)
    refs: list[FindingRef] = []
    for inp, res in zip(inputs, results):
        if isinstance(res, asyncio.CancelledError):
            raise res
        refs.append(_failed_ref(inp, wave, res) if isinstance(res, BaseException) else res)
    await env.journal.append(env.run_id, "dispatch.wave_done", {
        "wave": wave, "results": [{"agent_id": r.agent_id, "status": r.status, "strength": r.strength} for r in refs]})
    return refs


def _mode(env: AgentEnv, name: str, default: str) -> str:
    m = str(getattr(env.settings, name, default) or default).lower()
    return m if m in ("off", "shadow", "live") else default


async def _analyze(env: AgentEnv, recorder: RecordingGateway, wave: int) -> list[Signal]:
    """Deterministic analyzers over every record the tools have returned so far (no new tool calls).
    run_analyzers never raises; the journal write is best effort."""
    signals = run_analyzers(recorder.records)
    await env.journal.append(env.run_id, "analyzers.signals", {
        "wave": wave, "records": len(recorder.records),
        "signals": [{"kind": s.kind, "strength": s.strength, "evidence_ids": list(s.evidence_ids)} for s in signals]})
    return signals


async def _partial_findings(env: AgentEnv, refs: list[FindingRef]) -> list[StoredFinding]:
    """Best available findings for a partial report: stored rows if the DB answers, else in-memory refs."""
    try:
        return await load_findings(env)
    except Exception:
        log.exception("could not reload findings for partial report")
        return [StoredFinding.from_ref(r) for r in refs]


@traced("investigation", attrs=lambda env, *a, **k: {"nightwatch.run_id": env.run_id, "nightwatch.incident_id": env.incident_id},
        result_attrs=lambda r: {"nightwatch.confidence": getattr(r, "confidence", None), "nightwatch.partial": getattr(r, "partial", None)})
async def run_investigation(env: AgentEnv, incident_brief: str, severity: str | None, services: list[str], *,
                            run_subagent: RunSubagent | None = None) -> Report:
    """Investigate one incident end to end and return a Report (never raises, except on task cancellation)."""
    refs: list[FindingRef] = []
    decision: SynthesisOutput | None = None
    waves_run = 0
    error_note: str | None = None
    services = [s for s in (services or []) if isinstance(s, str)]
    # Every tool result the investigators (and the skeptic) receive is also recorded for the analyzers and
    # the timeline verifier: same redacted output, no extra calls. Analyzer mode `off` skips the analyzers.
    analyzer_mode = _mode(env, "analyzer_mode", "live")
    recorder = RecordingGateway(env.gateway)
    env = dataclasses.replace(env, gateway=recorder)
    signals: list[Signal] = []
    verification: Verification | None = None

    def report(findings: list[StoredFinding], unfinished: str | None) -> Report:
        try:
            return build_report(findings, decision, incident_brief=incident_brief, run_id=env.run_id,
                                incident_id=env.incident_id, waves=waves_run, unfinished_reason=unfinished,
                                error_note=error_note, signals=signals, verification=verification,
                                analyzer_mode=analyzer_mode)
        except Exception:   # the builder must not be the thing that loses the run; ship a bare partial report
            log.exception("report builder failed")
            return Report(run_id=env.run_id, incident_id=env.incident_id, incident_brief=incident_brief[:2000],
                          summary="Report assembly failed; see run events.", waves=waves_run,
                          unfinished_reason=unfinished or "error", partial=True)

    try:
        runner = run_subagent or _default_run_subagent()
        plan = await triage_incident(env, incident_brief, severity, services)       # never raises
        inputs = plan.inputs
        used_ids: set[str] = set()
        for wave in range(env.settings.max_synthesis_waves):
            used_ids |= {i.agent_id for i in inputs if i.agent_id}
            refs += await run_wave(env, inputs, wave, incident_brief, runner)
            waves_run = wave + 1
            if analyzer_mode != "off":
                signals = await _analyze(env, recorder, wave)
            result = await synthesize(env, incident_brief, wave, signals=signals)     # may raise -> partial report
            decision = result.decision
            if not decision.needs_more_research:
                break
            if wave + 1 >= env.settings.max_synthesis_waves:
                await env.journal.append(env.run_id, "synthesis.followups_ignored", {
                    "wave": wave, "reason": "max_synthesis_waves reached"})
                break
            # Follow-ups pass through the SAME filters as the first plan (unknown roles, duplicate ids,
            # caps, severity), with the follow-up cap on top. An empty result ends research: we do not
            # invent a `generalist` follow-up the model did not ask for.
            outcome = await apply_plan_filters(
                env, decision.follow_up_inputs, severity, services, stage=f"followup_{wave + 1}",
                reserved_ids=used_ids, max_inputs=env.settings.max_followups, empty_fallback=False)
            if not outcome.inputs:
                await env.journal.append(env.run_id, "synthesis.followups_ignored", {
                    "wave": wave, "reason": "no valid follow-up after filters"})
                break
            inputs = outcome.inputs
        final = await load_findings(env)
        rep = report(final, None)
        # Verification runs on the finished report's leading hypothesis and can only lower its confidence.
        # verify() never raises (except cancellation); its own errors become an `unverified` verdict.
        verification = await verify(env, rep, final, recorder.records, incident_brief=incident_brief,
                                    services=services, severity=severity)
        if verification is not None:
            rep = report(final, None)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - ship what we have: a partial report beats losing stored findings
        log.exception("investigation stage failed run=%s", env.run_id)
        metrics.inc("investigation_error")
        error_note = f"{type(exc).__name__}: {exc}"
        await env.journal.append(env.run_id, "dispatch.error", {"error": error_note[:500], "waves_run": waves_run})
        rep = report(await _partial_findings(env, refs), "error")
    try:     # tripwire hits recorded by the gateway; a journal read failure must not cost the report
        rep.security_notes = security_notes(await env.journal.events(env.run_id, EVENT_KIND))
    except Exception:  # noqa: BLE001
        log.warning("could not read injection tripwire events for run %s", env.run_id)
    await env.journal.append(env.run_id, "report.built", {
        "confidence": rep.confidence, "partial": rep.partial, "unfinished_reason": rep.unfinished_reason,
        "hypotheses": len(rep.hypotheses), "not_checked": len(rep.not_checked), "waves": rep.waves,
        "signals": len(rep.signals), "verification": rep.verification.verdict if rep.verification else None})
    return rep

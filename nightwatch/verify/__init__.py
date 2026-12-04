"""Verification pass: a deterministic timeline check plus an isolated skeptic agent, run on the leading
hypothesis after the last synthesis wave. Its verdict can only LOWER confidence (see synthesis.report).

Mode (Settings.verify_mode): off = not run; shadow = run and shown in the report but not applied to
confidence (so the lab can compare); live = applied. Fail-toward-less-confidence: any error or timeout in
the skeptic yields `unverified`, which caps confidence at moderate in live mode. Task cancellation (the
liveness watchdog) is NOT swallowed: it must reach the run lifecycle so the real stop reason is recorded.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable

from .. import metrics
from ..analyzers.base import Records
from .models import VERDICT_CAP, Alternative, Verification, VerifyCheck, combine
from .skeptic import run_skeptic
from .timeline import timeline_check

if TYPE_CHECKING:
    from ..agents.contracts import AgentEnv

log = logging.getLogger("nightwatch.verify")

SKIP_SEVERITIES = {"low", "info"}
SKIP_CONFIDENCE = {"weak", "inconclusive"}


def verify_mode(settings: Any) -> str:
    m = str(getattr(settings, "verify_mode", "shadow") or "shadow").lower()
    return m if m in ("off", "shadow", "live") else "shadow"


async def verify(env: "AgentEnv", report: Any, findings: Iterable[Any], records: Records, *,
                 incident_brief: str = "", services: Iterable[str] = (), severity: str | None = None,
                 alert_time: datetime | str | None = None) -> Verification | None:
    """Verify the report's top hypothesis. Returns None when verification does not apply (mode off, no
    hypothesis, low severity, confidence already weak or lower). Never raises except on task cancellation."""
    mode = verify_mode(env.settings)
    hyps = list(getattr(report, "hypotheses", None) or [])
    if mode == "off" or not hyps:
        return None
    if (severity or "").lower() in SKIP_SEVERITIES or getattr(report, "confidence", None) in SKIP_CONFIDENCE:
        await env.journal.append(env.run_id, "verify.skipped", {
            "severity": severity, "confidence": getattr(report, "confidence", None)})
        return None
    top = hyps[0]
    statement, citations = str(top.statement), [str(c) for c in top.citations]
    await env.journal.append(env.run_id, "verify.started", {"mode": mode, "citations": citations[:20]})

    verdicts: list[str] = []
    objections: list[str] = []
    checks: list[VerifyCheck] = []
    notes: list[str] = []
    sources: list[str] = []
    alternative: Alternative | None = None

    try:
        tl, looked_up = timeline_check(statement, citations, records, alert_time=alert_time, services=services)
        if looked_up:
            sources.append("timeline")
            verdicts.append("weakened" if tl else "holds")
            objections += tl
        else:
            notes.append("timeline: none of the cited records were returned by a tool in this run")
    except Exception as exc:      # a bug in the check must not take the report down; it just did not check
        log.exception("timeline check failed")
        notes.append(f"timeline check failed: {type(exc).__name__}")

    finding_ids = {c for f in findings for c in (getattr(f, "citations", None) or [])}
    seconds = max(10, min(300, int(getattr(env.settings, "verify_max_seconds", 90))))
    try:
        with env.progress.bounded(seconds, "verify"):
            sk = await asyncio.wait_for(run_skeptic(env, incident_brief, statement, citations,
                                                    finding_ids=finding_ids), timeout=seconds)
        sources.append("skeptic")
        verdicts.append(sk.verdict)
        objections += sk.objections
        checks += sk.checks
        notes += sk.notes
        alternative = sk.alternative
    except asyncio.CancelledError:
        raise
    except Exception as exc:      # fail toward LESS confidence: an unchecked conclusion is not a verified one
        reason = "timed out" if isinstance(exc, asyncio.TimeoutError) else f"{type(exc).__name__}: {exc}"
        log.warning("skeptic pass failed run=%s: %s", env.run_id, reason)
        metrics.inc("verify_errors")
        sources.append("skeptic")
        verdicts.append("unverified")
        notes.append(f"skeptic pass did not finish ({reason[:200]})")

    result = Verification(verdict=combine(verdicts), objections=list(dict.fromkeys(objections))[:20],
                          checks=checks, mode=mode, source="both" if len(sources) == 2 else "".join(sources),
                          alternative=alternative, notes=notes)
    metrics.inc("verify_verdicts", verdict=result.verdict, mode=mode)
    await env.journal.append(env.run_id, "verify.finished", {
        "mode": mode, "verdict": result.verdict, "source": result.source, "objections": result.objections[:10],
        "notes": result.notes[:5]})
    return result


__all__ = ["verify", "verify_mode", "timeline_check", "run_skeptic", "Verification", "VerifyCheck", "Alternative",
           "VERDICT_CAP", "combine"]

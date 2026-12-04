"""After a report is stored: note which prior incident it matches, then remember it.

`annotate_prior` reads which memory rows THIS run actually looked at (from its recorded tool calls), and marks a
hypothesis `prior_incident` only when it cites overlapping evidence ids or shares code-detected signal kinds with
that row. A text resemblance alone is never enough, so a prior note cannot become a conclusion by itself. In
`live` recurrence mode a match with a TRUSTED row also sets `incidents.recurrence_of`; in shadow mode it is only
journaled. Both steps are best-effort and never raise.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from ..db import Database
from ..journal import Journal
from . import store

log = logging.getLogger("nightwatch.memory")
_MEM_ID = re.compile(r"mem-(\d+)")


async def _returned_rows(db: Database, run_id: int, org: str) -> list[Any]:
    calls = await db.fetch(
        "SELECT output_excerpt FROM tool_calls WHERE run_id=$1 AND tool='incident_memory_search' AND NOT is_error", run_id)
    ids = sorted({int(m) for c in calls for m in _MEM_ID.findall(c["output_excerpt"] or "")})
    if not ids:
        return []
    return await db.fetch(
        "SELECT id, incident_id, status, evidence_ids, signal_kinds FROM incident_memory "
        "WHERE id = ANY($1::bigint[]) AND org=$2 AND status IN ('trusted','candidate')", ids, org)


def _hypothesis_kinds(report: dict[str, Any], cites: set[str]) -> set[str]:
    return {str(s["kind"]) for s in report.get("signals") or []
            if isinstance(s, dict) and s.get("kind") and cites & set(map(str, s.get("evidence_ids") or []))}


async def annotate_prior(db: Database, settings: Any, incident_id: int, run_id: int) -> int | None:
    """-> the matched prior incident id (best match), or None."""
    try:
        inc = await db.fetchrow("SELECT org, report FROM incidents WHERE id=$1 AND report_run_id=$2", incident_id, run_id)
        report = inc["report"] if inc else None
        if not isinstance(report, dict) or not report.get("hypotheses"):
            return None
        rows = [r for r in await _returned_rows(db, run_id, inc["org"]) if r["incident_id"] < incident_id]
        if not rows:
            return None
        best: tuple[Any, dict[str, Any]] | None = None
        notes: list[str] = []
        for h in report["hypotheses"]:
            if not isinstance(h, dict):
                continue
            cites = set(map(str, h.get("citations") or []))
            kinds = _hypothesis_kinds(report, cites)
            for r in rows:
                if (cites & set(r["evidence_ids"])) or (kinds & set(r["signal_kinds"])):
                    h["prior_incident"], h["prior_status"] = r["incident_id"], r["status"]
                    notes.append(f"- Hypothesis {h.get('rank', '?')} matches incident #{r['incident_id']} ({r['status']}); "
                                 "it rests on the evidence cited above, not on the earlier conclusion.")
                    if best is None and r["status"] == "trusted":
                        best = (r, h)
                    break
        if not notes:
            return None
        if isinstance(report.get("markdown"), str):
            report["markdown"] += "\n\n## Prior incidents\n\n" + "\n".join(notes)
        await db.execute("UPDATE incidents SET report=$2 WHERE id=$1 AND report_run_id=$3", incident_id, report, run_id)
        match = best[0]["incident_id"] if best else None
        mode = getattr(settings, "recurrence_mode", "shadow")
        if match is not None and mode == "live":
            await db.execute("UPDATE incidents SET recurrence_of=$2 WHERE id=$1 AND recurrence_of IS NULL", incident_id, match)
        await Journal(db).append(run_id, "memory.prior_matched", {"incident_id": incident_id, "prior_incident": match, "mode": mode,
                                                                  "annotated": len(notes)})
        return match
    except Exception:  # noqa: BLE001 - never disturbs the finished investigation
        log.exception("annotate_prior failed for incident %s", incident_id)
        return None


async def after_report(db: Database, settings: Any, incident_id: int, run_id: int) -> None:
    """The single hook the orchestrator calls once the report transaction has committed."""
    if not store.enabled():
        return
    await annotate_prior(db, settings, incident_id, run_id)
    await store.remember(db, incident_id)

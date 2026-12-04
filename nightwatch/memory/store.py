"""Incident memory store: remember a finished investigation, search past ones.

What memory is for: a past root cause is a HYPOTHESIS an investigator can test against current evidence. It is
never a shortcut. Nothing here starts, skips or ends an investigation; the only reader is the read-only
`incident_memory_search` tool.

Recall is gated three ways before a result is called "strong":
  1. score floor  : the best full-text rank must clear `memory_score_floor`;
  2. margin       : it must beat the runner-up by `memory_margin`, otherwise two near-equal past incidents make
                    the answer ambiguous and the caller is told so;
  3. track record : only a row a human acknowledged (`trusted`) can be strong; trust also decays with age and
                    drops when a human says the cause was wrong.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from .. import metrics
from ..db import Database
from .sanitize import RESOLUTION_CAP, ROOT_CAUSE_CAP, TITLE_CAP, clean_for_display, clean_for_storage, screen

log = logging.getLogger("nightwatch.memory")

DEFAULT_SCORE_FLOOR = 0.1
DEFAULT_MARGIN = 0.05
MIN_TRUST = 0.3                    # rows whose decayed trust fell below this are not returned
DECAY_PER_DAY = 0.99               # effective_trust = trust * 0.99 ** age_days, computed at read time
REMEMBER_CONFIDENCE = ("strong", "moderate")
SEARCH_STATUSES = ("trusted", "candidate")
MAX_RESULTS = 5

_STOP = frozenset("""a an and are as at be but by for from has have in into is it its of on or that the their this to
was were will with not no alert alerts firing critical high low warning error errors service services""".split())
_TOKEN = re.compile(r"[a-z][a-z0-9_]{1,31}")


def enabled() -> bool:
    """Operator kill switch: NIGHTWATCH_MEMORY=off stops writing and serving memory."""
    return os.getenv("NIGHTWATCH_MEMORY", "on").strip().lower() not in ("off", "0", "false", "no")


def knobs(settings: Any = None) -> tuple[float, float]:
    """(score floor, margin). Taken from Settings when it defines them, else from env, else the defaults."""
    def pick(attr: str, env: str, default: float) -> float:
        raw = getattr(settings, attr, None)
        if raw is None:
            raw = os.getenv(env)
        try:
            return float(raw) if raw is not None else default
        except (TypeError, ValueError):
            return default
    return pick("memory_score_floor", "MEMORY_SCORE_FLOOR", DEFAULT_SCORE_FLOOR), \
        pick("memory_margin", "MEMORY_MARGIN", DEFAULT_MARGIN)


def tokens(text: object, limit: int = 12) -> list[str]:
    """Lower-case word tokens without stop words, digits or very long runs, de-duplicated in order."""
    seen: dict[str, None] = {}
    for t in _TOKEN.findall(str(text or "").lower()):
        if t not in _STOP and len(seen) < limit:
            seen.setdefault(t, None)
    return list(seen)


def signature(title: object) -> str:
    """Normalised alert-title tokens: the stable part of how an alert is worded."""
    return " ".join(tokens(title))


def or_query(text: object) -> str | None:
    """A safe `to_tsquery` string (`oom | killed | payments`), or None when nothing searchable is left.
    Tokens are already restricted to [a-z0-9_], so model-written text can never inject tsquery operators."""
    toks = tokens(text)
    return " | ".join(toks) if toks else None


# ---------------------------------------------------------------- writing

@dataclass(frozen=True)
class Candidate:
    root_cause: str
    confidence: str
    evidence_ids: list[str]
    signal_kinds: list[str]
    resolution: str


def pick_candidate(report: dict[str, Any] | None) -> Candidate | None:
    """Code, not the model's prose summary, chooses what is worth remembering: the top-ranked hypothesis of a
    complete, confident, un-refuted report. Anything else is not memory material (a wrong or half-finished
    conclusion stored as knowledge would mislead later investigations)."""
    if not isinstance(report, dict):
        return None
    if report.get("confidence") not in REMEMBER_CONFIDENCE or report.get("partial") or report.get("unfinished_reason"):
        return None
    verification = report.get("verification")
    if isinstance(verification, dict) and verification.get("verdict") == "refuted":
        return None
    hyps = [h for h in report.get("hypotheses") or [] if isinstance(h, dict) and str(h.get("statement") or "").strip()]
    if not hyps:
        return None
    top = min(hyps, key=lambda h: h.get("rank") if isinstance(h.get("rank"), int) else 10**6)
    cites = [str(c) for c in top.get("citations") or [] if isinstance(c, str)][:30]
    cite_set = set(cites)
    kinds: list[str] = []
    for s in report.get("signals") or []:     # code-detected signals, when the report carries them
        if isinstance(s, dict) and s.get("kind") and (not cite_set or cite_set & set(map(str, s.get("evidence_ids") or []))):
            kinds.append(str(s["kind"]))
    actions = [str(a) for a in report.get("next_actions") or [] if str(a).strip()][:3]
    return Candidate(str(top["statement"]), str(report["confidence"]), cites, sorted(set(kinds))[:10], "; ".join(actions))


async def remember(db: Database, incident_id: int) -> int | None:
    """Store the distilled root cause of an investigated incident. Best-effort: never raises (a memory failure
    must not disturb a finished investigation). Idempotent: UNIQUE(incident_id) keeps the first note. Returns the
    row id, or None when the incident is not memory material."""
    try:
        inc = await db.fetchrow("SELECT org, service, title, report FROM incidents WHERE id=$1", incident_id)
        if inc is None:
            return None
        cand = pick_candidate(inc["report"])
        if cand is None:
            return None
        title = str(inc["title"] or "")
        # The rail looks at the RAW text (before neutralisation could mask a pattern). A hit does not drop the row:
        # it is kept as 'quarantined' evidence that a poisoning attempt happened, and search never returns it.
        verdict = screen(cand.root_cause, cand.resolution, title)
        status = "candidate" if verdict.allowed else "quarantined"
        row_id = await db.fetchval(
            """INSERT INTO incident_memory(org, incident_id, service, signature, root_cause, confidence,
                                           evidence_ids, signal_kinds, resolution, status)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
               ON CONFLICT (incident_id) DO NOTHING RETURNING id""",
            inc["org"], incident_id, inc["service"], clean_for_storage(signature(title), TITLE_CAP),
            clean_for_storage(cand.root_cause, ROOT_CAUSE_CAP), cand.confidence, cand.evidence_ids,
            cand.signal_kinds, clean_for_storage(cand.resolution, RESOLUTION_CAP) or None, status)
        if row_id is not None:
            metrics.inc("incident_memory_written_total", status=status)
            if status == "quarantined":
                log.warning("incident %s memory quarantined by %s", incident_id, verdict.rule_id)
        return row_id
    except Exception:  # noqa: BLE001 - best effort by design
        log.exception("remember failed for incident %s", incident_id)
        return None


# ---------------------------------------------------------------- reading

_SEARCH_SQL = """
WITH q AS (SELECT to_tsquery('english', $2) AS query),
cand AS (
  SELECT m.id, m.incident_id, m.service, m.root_cause, m.resolution, m.status, m.evidence_ids, m.signal_kinds,
         m.created_at,
         m.trust * power($6::float8, greatest(extract(epoch FROM (clock_timestamp() - m.updated_at)) / 86400.0, 0)) AS eff,
         extract(epoch FROM (clock_timestamp() - m.created_at)) / 86400.0 AS age_days,
         ts_rank_cd(m.tsv, q.query) AS score
    FROM incident_memory m, q
   WHERE m.org = $1 AND m.status = ANY($3::text[]) AND m.tsv @@ q.query
     AND ($4::text IS NULL OR lower(m.service) = lower($4))
     AND m.incident_id <> $5)
SELECT * FROM cand WHERE eff >= $7::float8 ORDER BY score DESC, eff DESC, id DESC LIMIT $8
"""


def recall_level(results: list[dict[str, Any]], floor: float, margin: float) -> str:
    """strong | ambiguous | none. Strong needs the score floor, a clear margin over the runner-up AND a trusted row;
    everything else that matched at all is only a hint."""
    if not results:
        return "none"
    top = results[0]
    second = results[1]["score"] if len(results) > 1 else 0.0
    if top["score"] >= floor and top["score"] - second >= margin and top["status"] == "trusted":
        return "strong"
    return "ambiguous"


async def search(db: Database, org: str, query: str, *, service: str | None = None, exclude_incident: int = 0,
                 limit: int = MAX_RESULTS, settings: Any = None) -> dict[str, Any]:
    """Ranked past incidents plus a recall verdict. Rows come back already redacted and neutralised."""
    floor, margin = knobs(settings)
    tsq = or_query(query)
    if tsq is None:
        return {"count": 0, "results": [], "recall": "none"}
    rows = await db.fetch(_SEARCH_SQL, org, tsq, list(SEARCH_STATUSES), service or None, int(exclude_incident or 0),
                          DECAY_PER_DAY, MIN_TRUST, max(1, min(MAX_RESULTS, int(limit))))
    results: list[dict[str, Any]] = []
    poisoned: list[int] = []
    for r in rows:
        # Second screen at read time: the rail's patterns may have grown since the row was written.
        if not screen(r["root_cause"], r["resolution"]).allowed:
            poisoned.append(r["id"])
            continue
        results.append({
            "id": f"mem-{r['id']}", "incident_id": r["incident_id"], "service": r["service"],
            "root_cause": clean_for_display(r["root_cause"], ROOT_CAUSE_CAP),
            "resolution": clean_for_display(r["resolution"], RESOLUTION_CAP) if r["resolution"] else None,
            "trust": round(float(r["eff"]), 3), "status": r["status"], "age_days": int(r["age_days"]),
            "score": round(float(r["score"]), 4), "evidence_ids": list(r["evidence_ids"]),
            "_row": r["id"]})
    if poisoned:
        await db.execute("UPDATE incident_memory SET status='quarantined', updated_at=clock_timestamp() WHERE id = ANY($1::bigint[])", poisoned)
        metrics.inc("incident_memory_quarantined_total", len(poisoned))
    return {"count": len(results), "results": results, "recall": recall_level(results, floor, margin)}


async def record_uses(db: Database, row_ids: list[int]) -> None:
    if row_ids:
        try:
            await db.execute("UPDATE incident_memory SET uses = uses + 1 WHERE id = ANY($1::bigint[])", row_ids)
        except Exception:  # noqa: BLE001 - a counter must never fail a search
            log.exception("could not record memory uses")


async def similar_incident_ids(db: Database, org: str, incident_id: int, text: str, service: str | None = None,
                               limit: int = 5) -> list[int]:
    """Past incident ids ranked by full-text similarity to `text`. Empty when memory has nothing (callers fall
    back to their own listing). Used by the recurrence agent's `search_incidents` tool."""
    try:
        found = await search(db, org, text, service=service, exclude_incident=incident_id, limit=limit)
        return [r["incident_id"] for r in found["results"] if r["incident_id"] < incident_id]
    except Exception:  # noqa: BLE001
        log.exception("similar_incident_ids failed")
        return []

"""Deterministic timeline verifier: does the leading hypothesis survive simple facts about its own citations?

Pure code over the records this run's tools returned. Each objection starts with a stable code:
    effect_before_cause      a cited change happened after the alert fired, or after the first cited error
                             of the same service (the symptom started before its supposed cause)
    merged_not_deployed      the hypothesis talks about a deploy/rollout/release but the cited change was
                             merged and never deployed
    uncovered_alert_services a service the alert names appears in none of the cited records
    single_source            every cited record comes from one kind of tool (one source, no corroboration)
The checks are deliberately conservative (cross-service timing is not judged) so a correct multi-cause
report is not weakened by a check that cannot see the causal chain.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable

from ..analyzers.base import Records, blob, parse_ts, record_ts

ERROR_LEVELS = {"error", "fatal", "critical", "crit", "emerg", "alert"}
CHANGE_KINDS = {"deploy", "config", "merge"}
DEPLOY_WORDS = re.compile(r"\b(deploy\w*|roll(?:ed)?[- ]?out\w*|releas\w*|shipped|ship)\b", re.IGNORECASE)


def _is_change(r: dict, records: Records) -> bool:
    return r in records.changes or (str(r.get("kind", "")).lower() in CHANGE_KINDS and "sha" in r)


def timeline_check(statement: str, citations: Iterable[str], records: Records, *,
                   alert_time: datetime | str | None = None, services: Iterable[str] = ()) -> tuple[list[str], int]:
    """Objections against one hypothesis, plus how many of its citations could be looked up (0 means this
    check had nothing to work with and says nothing either way)."""
    by_id = records.by_id()
    cited = [by_id[c] for c in dict.fromkeys(citations) if c in by_id]
    if not cited:
        return [], 0
    if isinstance(alert_time, str):
        alert_time = parse_ts(alert_time)
    objections: list[str] = []

    changes = [r for r in cited if _is_change(r, records)]
    errors = [r for r in cited if r in records.logs and str(r.get("level", "")).lower() in ERROR_LEVELS]
    for ch in changes:
        ts = record_ts(ch)
        if ts is None:
            continue
        if alert_time is not None and ts > alert_time:
            objections.append(f"effect_before_cause: cited change {ch['id']} ({ts.isoformat()}) happened after the "
                              f"alert fired ({alert_time.isoformat()})")
            continue
        same = [(t, e["id"]) for e in errors if e.get("service") and e.get("service") == ch.get("service")
                and (t := record_ts(e)) is not None]
        if same and ts > min(same)[0]:
            t, eid = min(same)
            objections.append(f"effect_before_cause: cited change {ch['id']} ({ts.isoformat()}) came after the first "
                              f"cited error {eid} ({t.isoformat()}) of the same service")
        if ch.get("deployed") is False and DEPLOY_WORDS.search(statement or ""):
            objections.append(f"merged_not_deployed: cited change {ch['id']} was merged but never deployed, yet the "
                              f"hypothesis describes a deploy")

    text = " ".join(blob(r).lower() for r in cited)
    missing = [s for s in dict.fromkeys(services) if isinstance(s, str) and s.strip() and s.lower() not in text]
    if missing:
        objections.append(f"uncovered_alert_services: no cited record mentions {', '.join(missing)}")

    sources = {records.capability.get(r["id"], "?") for r in cited}
    if len(sources) == 1:
        objections.append(f"single_source: all {len(cited)} cited record(s) come from {next(iter(sources))}")
    return objections, len(cited)


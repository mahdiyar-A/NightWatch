"""Alert intake: normalize -> fingerprint -> store -> correlate -> incident -> admission.

Nothing is dropped silently. The alert row is committed (with its incident) BEFORE admission runs,
so even if admission or the orchestrator fails the alert exists and an incident in `new` is picked
up by the drain loop's orphan rescue. A duplicate (same fingerprint) is acknowledged and does
nothing else.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .. import metrics
from ..admission.budget import lock_org
from ..admission.controller import AdmissionResult, StartRun, admit_or_queue
from ..config import Settings
from ..correlation.correlator import Correlator
from ..correlation.recurrence import RecurrenceVerdict, check_recurrence
from ..db import Database
from ..llm import LLM
from ..models import severity_rank
from .normalize import fingerprint, normalize
from .hygiene import decide

log = logging.getLogger("nightwatch.intake")


@dataclass
class IngestResult:
    alert_id: int | None
    duplicate: bool
    incident_id: int | None = None
    merged: bool = False                         # attached to an existing incident
    correlation: dict[str, Any] | None = None
    admission: AdmissionResult | None = None
    recurrence: RecurrenceVerdict | None = None
    suppressed: str | None = None


async def ingest_alert(db: Database, settings: Settings, source: str, raw: Any, *, start_run: StartRun,
                       llm: LLM | None = None, org: str | None = None,
                       correlator: Correlator | None = None) -> IngestResult:
    """Core of POST /alerts/{source}. `llm` is only used for the recurrence check on a brand-new
    incident (skipped when None or recurrence_mode is off)."""
    org = org or settings.org
    n = normalize(source, raw)
    fp = fingerprint(n.source, n.source_alert_id, n.title, n.service, org)
    correlator = correlator or Correlator(settings)

    async with db.transaction() as conn:
        # Same per-org lock admission uses: correlation reads "open incidents" and must not race
        # with another alert creating one, or two related alerts could each open an incident.
        await lock_org(conn, org)
        row = await conn.fetchrow(
            """INSERT INTO alerts(org, source, source_alert_id, title, service, severity, payload, fingerprint)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (fingerprint) DO NOTHING
               RETURNING id, received_at""",
            org, n.source, n.source_alert_id, n.title, n.service, n.severity, n.payload, fp)
        if row is None:
            existing = await conn.fetchrow("SELECT id, incident_id FROM alerts WHERE fingerprint=$1", fp)
            metrics.inc("alerts_duplicate_total", source=n.source)
            return IngestResult(existing["id"], True, existing["incident_id"])
        alert_id, received_at = row["id"], row["received_at"]
        metrics.inc("alerts_ingested_total", source=n.source)

        try:
            # A failed control lookup must not lose an alert or poison the transaction.
            async with conn.transaction():
                suppression = await decide(conn, org, n, received_at)
        except Exception:  # noqa: BLE001 - fail open for availability
            log.exception("suppression lookup failed; alert will be investigated")
            suppression = None
        if suppression:
            correlation = {"decision": "suppressed", "suppressed": suppression}
            await conn.execute("UPDATE alerts SET correlation=$2 WHERE id=$1", alert_id, correlation)
            metrics.inc("alerts_suppressed_total", reason=suppression.split(":", 1)[0])
            return IngestResult(alert_id, False, correlation=correlation, suppressed=suppression)

        decision = await correlator.correlate(conn, org=org, alert_id=alert_id, alert=n, received_at=received_at)
        target = decision.merge_into
        if target is not None:
            inc = await conn.fetchrow("SELECT severity FROM incidents WHERE id=$1 FOR UPDATE", target)
            sev = n.severity if inc and severity_rank(n.severity) < severity_rank(inc["severity"]) else (inc["severity"] if inc else n.severity)
            await conn.execute(
                "UPDATE incidents SET last_alert_at=$2, alert_count=alert_count+1, severity=$3 WHERE id=$1",
                target, received_at, sev)
            incident_id = target
        else:
            incident_id = await conn.fetchval(
                """INSERT INTO incidents(org, status, severity, service, title, opened_at, last_alert_at)
                   VALUES($1,'new',$2,$3,$4,$5,$5) RETURNING id""",
                org, n.severity, n.service, n.title, received_at)
        await conn.execute("UPDATE alerts SET incident_id=$2 WHERE id=$1", alert_id, incident_id)

    result = IngestResult(alert_id, False, incident_id, merged=target is not None, correlation=decision.as_json())

    if target is None and llm is not None and settings.recurrence_mode != "off":
        result.recurrence = await check_recurrence(db, settings, llm, incident_id)   # never raises

    try:
        result.admission = await admit_or_queue(db, settings, incident_id, None, start_run=start_run)
    except Exception:  # noqa: BLE001
        # The alert and incident are safely stored in `new`; the drain loop's orphan rescue queues
        # them. Surfacing a 500 to the alert source would only make it re-send a duplicate.
        log.exception("admission failed for incident %s; left for the drain loop", incident_id)
        metrics.inc("admission_errors_total")
    return result

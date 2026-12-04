"""Admission: decide whether an incident starts now or waits, without ever losing it.

Decision order (all inside one transaction under the per-org advisory lock):
  1. already queued            -> refresh its stored request, stay queued
  2. in flight / just dispatched -> nothing to do (double-start guard)
  3. other incidents waiting   -> queue as `waiting_turn` (no queue jumping past the drain's ordering)
  4. a budget is exhausted     -> queue with that budget's reason
  5. otherwise                 -> RESERVE (status=dispatched, dispatched_at) and commit,
                                  and only THEN call start_run.
Reserving before starting means two racing admissions can never both start the same incident,
and a crash between commit and start leaves a visible `dispatched` row for the stale sweep,
not a silent loss. A failed start releases the reservation and counts an attempt.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import asyncpg

from .. import metrics
from ..config import Settings
from ..db import Database
from ..journal import Journal
from ..models import (REASON_DISPATCH_FAILED, REASON_TEXT, REASON_WAITING, IncidentStatus)
from .budget import budget_block_reason, lock_org
from .request import build_request

log = logging.getLogger("nightwatch.admission")

# Injected by the orchestrator: starts the investigation for (incident_id, request).
# It must return promptly (spawn the run) and raise if the run could not be started.
StartRun = Callable[[int, dict[str, Any]], Awaitable[Any]]

_TERMINAL_OR_DONE = (IncidentStatus.INVESTIGATED, IncidentStatus.UNFINISHED,
                     IncidentStatus.MERGED, IncidentStatus.ABANDONED)


@dataclass
class AdmissionResult:
    decision: str                 # dispatched | queued | abandoned | noop
    incident_id: int
    status: str                   # incident status after the call
    reason: str | None = None     # queue reason code (queued/abandoned)
    started: bool = False         # start_run ran and succeeded
    detail: str | None = None

    @property
    def reason_text(self) -> str | None:
        return REASON_TEXT.get(self.reason or "")


def _one_line(err: BaseException, limit: int = 300) -> str:
    return " ".join(f"{type(err).__name__}: {err}".split())[:limit]


async def queue_incident(conn: asyncpg.Connection, incident_id: int, reason: str, request: dict[str, Any]) -> None:
    await conn.execute(
        """UPDATE incidents SET status='queued', queue_reason=$2, queued_request=$3,
                  queued_at=coalesce(queued_at, clock_timestamp()), dispatched_at=NULL
            WHERE id=$1""", incident_id, reason, request)


async def reserve(conn: asyncpg.Connection, incident_id: int, request: dict[str, Any]):
    """Mark the incident dispatched and return the reservation timestamp (our ownership token)."""
    return await conn.fetchval(
        """UPDATE incidents SET status='dispatched', dispatched_at=clock_timestamp(), queue_reason=NULL,
                  queued_request=$2
            WHERE id=$1 RETURNING dispatched_at""", incident_id, request)


async def admit_or_queue(db: Database, settings: Settings, incident_id: int,
                         request: dict[str, Any] | None = None, *, start_run: StartRun) -> AdmissionResult:
    """Admit the incident (start it) or queue it with a reason. Never raises for budget reasons;
    `request=None` builds the start request from the database under the lock, so a burst of
    merged alerts always stores the freshest one."""
    org = await db.fetchval("SELECT org FROM incidents WHERE id=$1", incident_id)
    if org is None:
        raise LookupError(f"incident {incident_id} not found")

    reserved_at = None
    async with db.transaction() as conn:
        await lock_org(conn, org)
        row = await conn.fetchrow(
            """SELECT status, queue_reason, dispatched_at,
                      dispatched_at > clock_timestamp() - make_interval(secs => $2::float8) AS guarded
                 FROM incidents WHERE id=$1 FOR UPDATE""", incident_id, float(settings.redispatch_guard_s))
        status = row["status"]
        request = request if request is not None else await build_request(conn, incident_id)

        if status == IncidentStatus.QUEUED:
            await conn.execute("UPDATE incidents SET queued_request=$2 WHERE id=$1", incident_id, request)
            result = AdmissionResult("queued", incident_id, status, row["queue_reason"])
        elif status in _TERMINAL_OR_DONE:
            # Merged/abandoned are closed; investigated/unfinished only restart by explicit user
            # continuation (P8), never because one more alert arrived.
            result = AdmissionResult("noop", incident_id, status)
        elif status == IncidentStatus.RUNNING or (status == IncidentStatus.DISPATCHED and row["guarded"]):
            result = AdmissionResult("dispatched", incident_id, status)
        else:
            # `new`, or a `dispatched` row older than the guard that never became a run.
            waiting = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM incidents WHERE org=$1 AND status='queued' AND id<>$2)", org, incident_id)
            block = REASON_WAITING if waiting else await budget_block_reason(conn, settings, org, incident_id)
            if block:
                await queue_incident(conn, incident_id, block, request)
                result = AdmissionResult("queued", incident_id, IncidentStatus.QUEUED, block)
            else:
                reserved_at = await reserve(conn, incident_id, request)
                result = AdmissionResult("dispatched", incident_id, IncidentStatus.DISPATCHED)

    metrics.inc("admission_total", decision=result.decision, reason=result.reason or "")
    if reserved_at is None:
        return result
    return await start_reserved(db, settings, incident_id, request, reserved_at, start_run=start_run, org=org)


async def start_reserved(db: Database, settings: Settings, incident_id: int, request: dict[str, Any],
                         reserved_at, *, start_run: StartRun, org: str) -> AdmissionResult:
    """Call start_run for a committed reservation; on failure release it (see release_failed)."""
    try:
        await start_run(incident_id, request)
    except asyncio.CancelledError:
        # Shutdown mid-start: give the slot back without blaming the incident, then propagate.
        await asyncio.shield(release_failed(db, settings, incident_id, request, reserved_at, org,
                                            error=None))
        raise
    except Exception as e:  # noqa: BLE001 - any start failure is handled the same way
        log.warning("start_run failed for incident %s: %s", incident_id, _one_line(e))
        return await release_failed(db, settings, incident_id, request, reserved_at, org, error=e)
    return AdmissionResult("dispatched", incident_id, IncidentStatus.DISPATCHED, started=True)


async def release_failed(db: Database, settings: Settings, incident_id: int, request: dict[str, Any],
                         reserved_at, org: str, *, error: BaseException | None) -> AdmissionResult:
    """Undo a reservation whose start failed: clear dispatched_at (it must not count against the
    rate budgets), bump start_attempts, then re-queue as `dispatch_failed` or, at
    max_start_attempts, abandon WITH a reason. Only touches the row if it is still our reservation
    (a run that managed to register itself keeps its state)."""
    async with db.transaction() as conn:
        await lock_org(conn, org)
        row = await conn.fetchrow(
            "SELECT status, start_attempts FROM incidents WHERE id=$1 AND status='dispatched' "
            "AND dispatched_at=$2 FOR UPDATE", incident_id, reserved_at)
        if row is None:
            cur = await conn.fetchval("SELECT status FROM incidents WHERE id=$1", incident_id)
            return AdmissionResult("dispatched", incident_id, cur or IncidentStatus.DISPATCHED)
        attempts = row["start_attempts"] + (1 if error is not None else 0)
        if error is not None and attempts >= settings.max_start_attempts:
            detail = f"abandoned after {attempts} failed start attempts; last error: {_one_line(error)}"
            await conn.execute(
                """UPDATE incidents SET status='abandoned', start_attempts=$2, dispatched_at=NULL,
                          queue_reason=$3, unfinished_reason='error', summary=$4 WHERE id=$1""",
                incident_id, attempts, REASON_DISPATCH_FAILED, detail)
            result = AdmissionResult("abandoned", incident_id, IncidentStatus.ABANDONED,
                                     REASON_DISPATCH_FAILED, detail=detail)
        else:
            await conn.execute(
                """UPDATE incidents SET status='queued', start_attempts=$2, dispatched_at=NULL,
                          queue_reason=$3, queued_request=$4,
                          queued_at=coalesce(queued_at, clock_timestamp()) WHERE id=$1""",
                incident_id, attempts, REASON_DISPATCH_FAILED, request)
            result = AdmissionResult("queued", incident_id, IncidentStatus.QUEUED, REASON_DISPATCH_FAILED,
                                     detail=_one_line(error) if error else None)
    metrics.inc("start_failures_total", outcome=result.decision)
    await Journal(db).append(None, "admission_start_failed", {
        "incident_id": incident_id, "outcome": result.decision, "attempts": attempts,
        "error": _one_line(error) if error else "cancelled"})
    return result

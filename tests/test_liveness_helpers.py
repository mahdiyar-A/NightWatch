"""Shared helpers for the liveness tests (no tests in this module)."""
from __future__ import annotations


async def make_run(db, *, incident_status="running", run_status="running", heartbeat_age_s: float | None = 0,
                   started_age_s: float = 0, title="svc down"):
    """Insert an incident and a run. heartbeat_age_s=None leaves heartbeat_at NULL."""
    inc = await db.fetchval(
        "INSERT INTO incidents(status, title, service, severity, dispatched_at) "
        "VALUES($1,$2,'api','high', clock_timestamp()) RETURNING id", incident_status, title)
    run = await db.fetchval(
        "INSERT INTO runs(incident_id, status, started_at, heartbeat_at) VALUES($1,$2,"
        "clock_timestamp() - make_interval(secs => $3::float8),"
        "CASE WHEN $4::float8 IS NULL THEN NULL ELSE clock_timestamp() - make_interval(secs => $4::float8) END)"
        " RETURNING id", inc, run_status, float(started_age_s),
        None if heartbeat_age_s is None else float(heartbeat_age_s))
    return inc, run


async def run_row(db, run_id):
    return dict(await db.fetchrow("SELECT * FROM runs WHERE id=$1", run_id))


async def inc_row(db, inc_id):
    return dict(await db.fetchrow("SELECT * FROM incidents WHERE id=$1", inc_id))

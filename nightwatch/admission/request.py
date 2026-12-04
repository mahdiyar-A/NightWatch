"""The stored start request: everything needed to launch an investigation identically later."""
from __future__ import annotations

from typing import Any

import asyncpg

_BRIEF_ALERTS = 10


async def build_request(conn: asyncpg.Connection, incident_id: int) -> dict[str, Any]:
    inc = await conn.fetchrow(
        "SELECT id, org, title, service, severity, alert_count, opened_at FROM incidents WHERE id=$1", incident_id)
    if inc is None:
        raise LookupError(f"incident {incident_id} not found")
    alerts = await conn.fetch(
        "SELECT id, source, title, service, severity, received_at FROM alerts "
        "WHERE incident_id=$1 ORDER BY id DESC LIMIT $2", incident_id, _BRIEF_ALERTS)
    services = sorted({a["service"] for a in alerts if a["service"]} | ({inc["service"]} if inc["service"] else set()))
    lines = [f"Incident #{inc['id']}: {inc['title'] or '(untitled)'}",
             f"Severity: {inc['severity'] or 'unknown'}",
             f"Services: {', '.join(services) or 'unknown'}",
             f"Alerts in this incident: {inc['alert_count']} (newest {min(len(alerts), _BRIEF_ALERTS)} listed)"]
    for a in alerts:
        lines.append(f"- [{a['received_at'].isoformat(timespec='seconds')}] {a['source']}: {a['title']}"
                     f" (service={a['service'] or '?'}, severity={a['severity'] or '?'})")
    return {
        "incident_id": inc["id"],
        "org": inc["org"],
        "title": inc["title"],
        "severity": inc["severity"],
        "services": services,
        "alert_count": inc["alert_count"],
        "alert_ids": [a["id"] for a in alerts],
        "brief": "\n".join(lines),
    }

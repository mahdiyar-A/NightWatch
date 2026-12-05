"""The stored start request: everything needed to launch an investigation identically later."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

_BRIEF_ALERTS = 10
_TIME_KEYS = ("startsAt", "fired_at", "occurred_at", "timestamp", "time", "created_at", "triggered_at")


def event_time(payload: Any) -> datetime | None:
    """When the problem started according to the alert itself (monitoring tools put it in different fields).
    Investigators must query the window around THIS time, not around when the webhook happened to arrive."""
    if not isinstance(payload, dict):
        return None
    layers = [payload] + [v for v in payload.values() if isinstance(v, dict)]
    for layer in layers:
        for k in _TIME_KEYS:
            v = layer.get(k)
            if isinstance(v, str):
                try:
                    d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
                except ValueError:
                    continue
                return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return None


async def build_request(conn: asyncpg.Connection, incident_id: int) -> dict[str, Any]:
    inc = await conn.fetchrow(
        "SELECT id, org, title, service, severity, alert_count, opened_at FROM incidents WHERE id=$1", incident_id)
    if inc is None:
        raise LookupError(f"incident {incident_id} not found")
    alerts = await conn.fetch(
        "SELECT id, source, title, service, severity, received_at, payload FROM alerts "
        "WHERE incident_id=$1 ORDER BY id DESC LIMIT $2", incident_id, _BRIEF_ALERTS)
    services = sorted({a["service"] for a in alerts if a["service"]} | ({inc["service"]} if inc["service"] else set()))
    lines = [f"Incident #{inc['id']}: {inc['title'] or '(untitled)'}",
             f"Severity: {inc['severity'] or 'unknown'}",
             f"Services: {', '.join(services) or 'unknown'}",
             f"Alerts in this incident: {inc['alert_count']} (newest {min(len(alerts), _BRIEF_ALERTS)} listed)"]
    # Anchor every time-windowed tool call: the alert's own event time, falling back to when it was received.
    anchor = next((d for d in (event_time(a["payload"]) for a in alerts) if d), None) or alerts[0]["received_at"] if alerts else None
    if anchor is not None:
        lo, hi = anchor - timedelta(minutes=60), anchor + timedelta(minutes=15)
        lines.append(f"Alert time (UTC): {anchor.isoformat(timespec='seconds')}. Use this window for logs, metrics and "
                     f"deploy history unless the evidence points elsewhere: start={lo.isoformat(timespec='seconds')} "
                     f"end={hi.isoformat(timespec='seconds')}")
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

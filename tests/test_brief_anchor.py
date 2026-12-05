"""The brief tells investigators WHEN to look: the alert's own event time, not the webhook arrival time."""
from datetime import datetime, timezone

from nightwatch.admission.request import build_request, event_time


def test_event_time_reads_common_monitoring_fields_and_nested_payloads():
    assert event_time({"startsAt": "2026-03-02T14:05:00Z"}) == datetime(2026, 3, 2, 14, 5, tzinfo=timezone.utc)
    assert event_time({"payload": {"fired_at": "2026-03-02T14:05:00+00:00"}}).hour == 14
    assert event_time({"time": "not a time"}) is None and event_time("text") is None and event_time({}) is None


async def test_brief_carries_a_window_around_the_alert_time(db):
    inc = await db.fetchval("INSERT INTO incidents(title, service, severity) VALUES('t','svc','high') RETURNING id")
    await db.execute("INSERT INTO alerts(source, source_alert_id, title, service, payload, fingerprint, incident_id) "
                     "VALUES('x','1','t','svc',$1,'fp-anchor',$2)", {"fired_at": "2026-03-02T14:05:00Z"}, inc)
    async with db.pool.acquire() as conn:
        req = await build_request(conn, inc)
    assert "Alert time (UTC): 2026-03-02T14:05:00+00:00" in req["brief"]
    assert "start=2026-03-02T13:05:00+00:00 end=2026-03-02T14:20:00+00:00" in req["brief"]

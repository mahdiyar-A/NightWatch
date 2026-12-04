"""Messy real-world inputs to the HTTP surface must produce clean 4xx, never 500s or hung incidents."""
import httpx
import pytest

from nightwatch.api import app
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch


@pytest.fixture
async def client(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", max_per_window=1000))
    app.state.nightwatch = nw
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c, nw
    await nw.wait_for_idle()


async def test_bad_bodies_are_rejected_cleanly(client):
    c, _ = client
    assert (await c.post("/alerts/x", content=b"not json", headers={"content-type": "application/json"})).status_code in (400, 422)
    assert (await c.post("/alerts/x", json=["a", "list"])).status_code in (400, 422)
    assert (await c.post("/alerts/x", json={})).status_code in (200, 400, 422)      # empty alert: accepted or rejected, never 500


async def test_unknown_and_hostile_identifiers(client):
    c, _ = client
    assert (await c.get("/api/incidents/999999")).status_code == 404
    assert (await c.get("/api/incidents/abc")).status_code in (404, 422)
    assert (await c.post("/api/replay/does_not_exist")).status_code == 404
    assert (await c.post("/api/replay/..%2f..%2fetc")).status_code in (404, 422)
    assert (await c.post("/api/incidents/999999/continue")).status_code in (404, 409)


async def test_huge_and_odd_payloads_do_not_break_intake(client):
    c, nw = client
    big = {"source_alert_id": "big", "title": "x" * 200_000, "service": "s" * 5000,
           "severity": "💥", "payload": {"scenario": "oom_killed", "blob": "y" * 500_000}}
    r = await c.post("/alerts/test", json=big)
    assert r.status_code == 200, r.text
    await nw.wait_for_idle()
    unicode_alert = {"source_alert_id": "u\u0000x", "title": "pod \u202e redniM", "service": "svc\n\r"}
    assert (await c.post("/alerts/test", json=unicode_alert)).status_code in (200, 400, 422)


async def test_duplicate_burst_is_idempotent(client):
    import asyncio
    c, nw = client
    alert = {"source_alert_id": "same", "title": "outage", "service": "svc", "payload": {"scenario": "oom_killed"}}
    rs = await asyncio.gather(*[c.post("/alerts/test", json=alert) for _ in range(20)])
    assert all(r.status_code == 200 for r in rs)
    await nw.wait_for_idle()
    assert await nw.db.fetchval("SELECT count(*) FROM alerts WHERE source_alert_id='same'") == 1
    assert await nw.db.fetchval("SELECT count(*) FROM incidents") == 1


async def test_alertmanager_batch_and_resolution_over_http(client):
    c, nw = client
    batch = {"status": "firing", "alerts": [
        {"status": "firing", "labels": {"alertname": "A", "service": "s1", "scenario": "oom_killed"}, "fingerprint": "f1",
         "annotations": {"summary": "pods restarting"}},
        {"status": "firing", "labels": {"alertname": "B", "service": "s2", "scenario": "bad_deploy"}, "fingerprint": "f2",
         "annotations": {"summary": "5xx spike"}}]}
    r = (await c.post("/alerts/alertmanager", json=batch)).json()
    assert r["alerts"] == 2
    await nw.wait_for_idle()
    assert await nw.db.fetchval("SELECT count(*) FROM alerts") == 2
    resolved = {"status": "resolved", "alerts": [{"status": "resolved", "labels": {"alertname": "A", "service": "s1"}}]}
    assert (await c.post("/alerts/alertmanager", json=resolved)).json() == {"ignored": True, "alerts": 0}

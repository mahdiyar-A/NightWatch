"""API authentication, abuse limits and continuation admission (review F1)."""
import httpx
import pytest

from nightwatch.api import MAX_ALERT_BODY, app
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("NIGHTWATCH_API_KEY", "WEBHOOK_TOKEN", "SLACK_BOT_TOKEN", "EFFECTS_AUTO_AUTHORIZE",
              "NIGHTWATCH_RATE_LIMIT_PER_MIN"):
        monkeypatch.delenv(k, raising=False)


def _client(nw):
    app.state.nightwatch = nw
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def _investigated_incident(db):
    inc = await db.fetchval("INSERT INTO incidents(status) VALUES('investigated') RETURNING id")
    await db.execute("INSERT INTO runs(incident_id, status) VALUES($1,'completed')", inc)
    return inc


async def test_real_model_without_key_fails_closed_and_demo_effect_never_posts(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), llm_provider="anthropic"))
    inc = await _investigated_incident(db)
    async with _client(nw) as c:
        assert (await c.get("/healthz")).status_code == 200
        for method, path in [("post", f"/api/incidents/{inc}/demo-effect"), ("post", "/api/flood"),
                             ("get", "/api/incidents"), ("post", "/alerts/x"), ("get", "/metrics")]:
            r = await getattr(c, method)(path)
            assert r.status_code == 401, (path, r.status_code)
    assert nw.slack.count() == 0


async def test_key_accepted_as_bearer_or_header_and_wrong_key_rejected(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_API_KEY", "s3cret-key")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), llm_provider="anthropic"))
    inc = await _investigated_incident(db)
    async with _client(nw) as c:
        assert (await c.get("/api/incidents")).status_code == 401
        assert (await c.get("/api/incidents", headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await c.get("/api/incidents", headers={"Authorization": "Bearer s3cret-key"})).status_code == 200
        assert (await c.get("/api/incidents", headers={"X-API-Key": "s3cret-key"})).status_code == 200
        # Even authenticated, the demo-only endpoints do not exist outside the scripted demo.
        h = {"X-API-Key": "s3cret-key"}
        assert (await c.post(f"/api/incidents/{inc}/demo-effect", headers=h)).status_code == 404
        assert (await c.post("/api/flood", headers=h)).status_code == 404
    assert nw.slack.count() == 0


async def test_key_set_is_required_even_in_scripted_demo(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_API_KEY", "k")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir)))
    async with _client(nw) as c:
        assert (await c.get("/api/incidents")).status_code == 401
        assert (await c.get("/")).status_code == 200          # static console page carries no data


async def test_live_effects_require_key_even_with_scripted_model(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("EFFECTS_AUTO_AUTHORIZE", "1")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir)))
    async with _client(nw) as c:
        assert (await c.get("/api/incidents")).status_code == 401


async def test_webhook_token_admits_only_alert_intake(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("WEBHOOK_TOKEN", "hook")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), llm_provider="anthropic", recurrence_mode="off"))
    nw.start_run = _no_run(db)
    alert = {"source_alert_id": "w1", "title": "t", "service": "s"}
    async with _client(nw) as c:
        assert (await c.post("/alerts/x", json=alert)).status_code == 401
        assert (await c.post("/alerts/x", json=alert, headers={"Authorization": "Bearer hook"})).status_code == 200
        assert (await c.get("/api/incidents", headers={"Authorization": "Bearer hook"})).status_code == 401


async def test_alert_body_and_batch_caps(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off"))
    nw.start_run = _no_run(db)
    async with _client(nw) as c:
        big = b'{"title": "' + b"x" * (MAX_ALERT_BODY + 10) + b'"}'
        assert (await c.post("/alerts/x", content=big, headers={"content-type": "application/json"})).status_code == 413
        batch = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": f"A{i}"}, "fingerprint": f"f{i}"}
                                                for i in range(500)]}
        assert (await c.post("/alerts/alertmanager", json=batch)).status_code == 413
    assert await db.fetchval("SELECT count(*) FROM alerts") == 0


async def test_open_demo_rate_limits_expensive_endpoints(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_RATE_LIMIT_PER_MIN", "2")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", max_per_window=1000))
    nw.start_run = _no_run(db)
    async with _client(nw) as c:
        codes = [(await c.post("/api/replay/oom_killed")).status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        assert (await c.get("/api/incidents")).status_code == 200      # cheap reads are not limited


async def test_flood_does_not_starve_genuine_alerts(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off"))
    nw.start_run = _no_run(db)
    async with _client(nw) as c:
        assert (await c.post("/api/flood?n=200")).status_code == 200
    genuine = await nw.ingest("alertmanager", {"source_alert_id": "real-1", "title": "checkout 5xx",
                                               "service": "checkout", "severity": "critical"})
    assert genuine.admission.decision == "dispatched", genuine.admission


async def test_continue_goes_through_admission(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), max_concurrent=1))

    async def fake_start(incident_id, request):
        await db.execute("INSERT INTO runs(incident_id) VALUES($1)", incident_id)
        await db.execute("UPDATE incidents SET status='running' WHERE id=$1", incident_id)
    nw.start_run = fake_start
    ids = [await db.fetchval("INSERT INTO incidents(status, unfinished_reason) VALUES('unfinished','error') RETURNING id")
           for _ in range(4)]
    async with _client(nw) as c:
        rs = [await c.post(f"/api/incidents/{i}/continue") for i in ids]
    assert [r.status_code for r in rs] == [200, 409, 409, 409]
    assert "budget_at_capacity" in rs[1].json()["detail"]
    assert await db.fetchval("SELECT count(*) FROM runs WHERE status='running'") == 1
    # A refused continuation keeps its slot and its incident state.
    row = await db.fetchrow("SELECT status, continuation_count, dispatched_at FROM incidents WHERE id=$1", ids[1])
    assert (row["status"], row["continuation_count"], row["dispatched_at"]) == ("unfinished", 0, None)


def _no_run(db):
    async def start(incident_id, request):
        await db.execute("UPDATE incidents SET status='investigated' WHERE id=$1", incident_id)
    return start

"""Serverless mode (NIGHTWATCH_SERVERLESS=1): no loops, inline completion, /api/tick, cron auth, pooling, deploy files."""
import asyncio
import json
import os
import time
import tomllib
from pathlib import Path

import httpx
import pytest

from nightwatch import api as api_module
from nightwatch import config as config_module
from nightwatch import db as db_module
from nightwatch.api import app
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("NIGHTWATCH_API_KEY", "WEBHOOK_TOKEN", "SLACK_BOT_TOKEN", "EFFECTS_AUTO_AUTHORIZE", "CRON_SECRET",
              "NIGHTWATCH_RATE_LIMIT_PER_MIN", "NIGHTWATCH_SERVERLESS", "NIGHTWATCH_REQUEST_BUDGET_S",
              "DATABASE_POOLER", "DB_POOL_MIN", "DB_POOL_MAX"):
        monkeypatch.delenv(k, raising=False)


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=120)


def _worker(db, fixtures_dir, **kw):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", max_per_window=1000, **kw))
    app.state.nightwatch = nw
    return nw


async def test_lifespan_starts_no_loops_in_serverless_mode(database_url, monkeypatch):
    monkeypatch.setattr(config_module, "load_dotenv", lambda *a, **k: None)   # never read a developer .env here
    monkeypatch.setenv("DATABASE_URL", database_url)
    previous = getattr(app.state, "nightwatch", None)
    try:
        monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
        async with api_module.lifespan(app):
            assert app.state.nightwatch.loops == []
            assert app.state.nightwatch.db.pool.get_max_size() == 5       # small default pool per function instance
        monkeypatch.delenv("NIGHTWATCH_SERVERLESS")
        async with api_module.lifespan(app):
            assert len(app.state.nightwatch.loops) == 3                    # default mode is unchanged
    finally:
        app.state.nightwatch = previous


async def test_serverless_requires_database_url(monkeypatch):
    monkeypatch.setattr(config_module, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        await api_module._boot(app)


async def test_replay_completes_inside_the_request(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    nw = _worker(db, fixtures_dir)
    async with _client() as c:
        r = await c.post("/api/replay/oom_killed")
    assert r.status_code == 200 and r.json()["status"] == "investigated", r.json()
    assert not nw.tasks                                                   # nothing left running after the response
    assert await db.fetchval("SELECT status FROM runs WHERE incident_id=$1", r.json()["incident_id"]) == "completed"
    assert nw.slack.count() == 1                                          # its effect was delivered inline too


async def test_alert_intake_completes_inside_the_request(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    nw = _worker(db, fixtures_dir)
    alert = {"source_alert_id": "s1", "title": "pods restarting", "service": "api", "payload": {"scenario": "oom_killed"}}
    async with _client() as c:
        assert (await c.post("/alerts/test", json=alert)).status_code == 200
    assert not nw.tasks
    assert await db.fetchval("SELECT status FROM incidents") == "investigated"


async def test_request_budget_bounds_the_wait(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    monkeypatch.setenv("NIGHTWATCH_REQUEST_BUDGET_S", "1")
    nw = _worker(db, fixtures_dir)

    async def slow(*a):
        await asyncio.sleep(30)
    nw._run = slow
    t0 = time.monotonic()
    async with _client() as c:
        assert (await c.post("/api/replay/oom_killed")).status_code == 200
    assert time.monotonic() - t0 < 10
    assert nw.tasks                                       # left running (not cancelled): the sweeper owns it if killed
    await nw.stop()


async def test_default_mode_does_not_wait(db, fixtures_dir):
    nw = _worker(db, fixtures_dir)

    async def slow(*a):
        await asyncio.sleep(30)
    nw._run = slow
    t0 = time.monotonic()
    async with _client() as c:
        assert (await c.post("/api/replay/oom_killed")).status_code == 200
    assert time.monotonic() - t0 < 5
    await nw.stop()


async def test_tick_recovers_a_stranded_run_and_drains_the_queue(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    nw = _worker(db, fixtures_dir)
    # A function killed mid-investigation: run still 'running', heartbeat long silent.
    dead = await db.fetchval("INSERT INTO incidents(status, title) VALUES('running','killed') RETURNING id")
    dead_run = await db.fetchval("INSERT INTO runs(incident_id, status, heartbeat_at, started_at) VALUES($1,'running',"
                                 "clock_timestamp() - interval '1 hour', clock_timestamp() - interval '1 hour') RETURNING id", dead)
    queued = []
    for i, sev in enumerate(("low", "critical")):
        inc = await db.fetchval("INSERT INTO incidents(status, severity, title, queue_reason, queued_at) "
                                "VALUES('queued',$1,$2,'queue_ahead',clock_timestamp()) RETURNING id", sev, f"q{i}")
        await db.execute("INSERT INTO alerts(source, source_alert_id, title, fingerprint, incident_id, payload) "
                         "VALUES('t',$1,'pods restarting',$1,$2,$3)", f"a{i}", inc, {"scenario": "oom_killed"})
        queued.append(inc)
    async with _client() as c:
        r = await c.get("/api/tick")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["swept"]["interrupted"] == [dead_run]
    assert body["drain"]["started"] == [queued[1], queued[0]]           # severity first, as the queue shows
    assert body["runs"] == {"started": 2, "finished": 2, "pending": 0}
    run = await db.fetchrow("SELECT status, stop_reason FROM runs WHERE id=$1", dead_run)
    assert (run["status"], run["stop_reason"]) == ("failed", "interrupted")
    inc = await db.fetchrow("SELECT status, unfinished_reason FROM incidents WHERE id=$1", dead)
    assert (inc["status"], inc["unfinished_reason"]) == ("unfinished", "interrupted")
    assert [await db.fetchval("SELECT status FROM incidents WHERE id=$1", i) for i in queued] == ["investigated"] * 2
    assert not nw.tasks


async def test_tick_reconciles_an_effect_left_in_flight(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    nw = _worker(db, fixtures_dir)
    inc = await db.fetchval("INSERT INTO incidents(status) VALUES('investigated') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id, status) VALUES($1,'completed') RETURNING id", inc)
    eff = await nw.effects.create_effect(run, "slack", {"incident_id": inc}, {"channel": "c", "text": "x"},
                                         incident_id=inc, stable_target="t")
    # Killed after committing intent, before the call: started + unobserved, stale.
    await db.execute("UPDATE effects SET permission='authorized', dispatch='started', attempts=1, "
                     "updated_at=clock_timestamp() - interval '1 hour' WHERE id=$1", eff.id)
    async with _client() as c:
        assert (await c.post("/api/tick")).status_code == 200
    row = await db.fetchrow("SELECT outcome, evidence FROM effects WHERE id=$1", eff.id)
    assert "recovered_inflight_attempt" in row["evidence"] and row["outcome"] != "unobserved"


async def test_tick_auth_cron_secret_or_api_key(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_SERVERLESS", "1")
    monkeypatch.setenv("NIGHTWATCH_API_KEY", "api-key")
    monkeypatch.setenv("CRON_SECRET", "cron-secret")
    _worker(db, fixtures_dir)
    async with _client() as c:
        assert (await c.get("/api/tick")).status_code == 401
        assert (await c.get("/api/tick", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await c.get("/api/tick", headers={"Authorization": "Bearer cron-secret"})).status_code == 200
        assert (await c.post("/api/tick", headers={"Authorization": "Bearer api-key"})).status_code == 200
        assert (await c.get("/api/tick", headers={"X-API-Key": "api-key"})).status_code == 200
        # the cron secret opens /api/tick only
        assert (await c.get("/api/incidents", headers={"Authorization": "Bearer cron-secret"})).status_code == 401
        assert (await c.post("/api/replay/oom_killed", headers={"Authorization": "Bearer cron-secret"})).status_code == 401


async def test_tick_needs_the_cron_secret_even_in_the_open_demo(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "cron-secret")
    _worker(db, fixtures_dir)
    async with _client() as c:
        assert (await c.get("/api/tick")).status_code == 401
        assert (await c.get("/api/tick", headers={"Authorization": "Bearer cron-secret"})).status_code == 200
        assert (await c.get("/api/incidents")).status_code == 200           # the open demo stays open otherwise


async def test_pooler_mode_disables_statement_cache_and_reads_pool_sizes(database_url, monkeypatch):
    captured = {}
    real = db_module.asyncpg.create_pool

    async def spy(url, **kw):
        captured.update(kw)
        return await real(url, **kw)
    monkeypatch.setattr(db_module.asyncpg, "create_pool", spy)
    monkeypatch.setenv("DATABASE_POOLER", "1")
    monkeypatch.setenv("DB_POOL_MIN", "1")
    monkeypatch.setenv("DB_POOL_MAX", "3")
    d = await db_module.Database.connect(database_url)
    try:
        assert await d.fetchval("SELECT 1") == 1
        assert (captured["statement_cache_size"], captured["min_size"], captured["max_size"]) == (0, 1, 3)
    finally:
        await d.close()
    captured.clear()
    monkeypatch.delenv("DATABASE_POOLER")
    d = await db_module.Database.connect(database_url, max_size=4)       # explicit sizes still win
    await d.close()
    assert "statement_cache_size" not in captured and captured["max_size"] == 4


def test_requirements_match_pyproject_runtime_dependencies():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    lines = [ln.strip() for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    assert [ln for ln in lines if ln and not ln.startswith("#")] == deps


def test_vercel_config_and_entry(monkeypatch):
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert cfg["functions"]["api/index.py"]["maxDuration"] == 300
    assert {"path": "/api/tick", "schedule": "* * * * *"} in cfg["crons"]
    assert cfg["rewrites"] == [{"source": "/(.*)", "destination": "/api/index"}]
    ignored = (ROOT / ".vercelignore").read_text(encoding="utf-8").split()
    assert {".venv", ".pgdata", ".local", "tests"} <= set(ignored)
    # The entry exposes the same ASGI app; load it without leaking its env defaults into this process.
    import importlib.util
    monkeypatch.setattr(os, "environ", dict(os.environ))
    spec = importlib.util.spec_from_file_location("vercel_entry", ROOT / "api" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.app is app and os.environ["NIGHTWATCH_SERVERLESS"] == "1"


def test_env_example_lists_every_deploy_variable():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("DATABASE_URL", "DATABASE_POOLER", "DB_POOL_MIN", "DB_POOL_MAX", "NIGHTWATCH_API_KEY", "WEBHOOK_TOKEN",
                 "CRON_SECRET", "NIGHTWATCH_SERVERLESS", "NIGHTWATCH_REQUEST_BUDGET_S", "SLACK_BOT_TOKEN",
                 "SLACK_SIGNING_SECRET", "LLM_PROVIDER", "ANTHROPIC_API_KEY", "MODELS_CONFIG", "PROMETHEUS_URL"):
        assert f"{name}=" in text, name
    # every Settings field read from the environment is documented
    import inspect
    src = inspect.getsource(Settings.from_env)
    import re
    for name in re.findall(r'(?:env_int|env_float|env_str|mode)\("([A-Z_]+)"', src):
        assert f"{name}=" in text, name

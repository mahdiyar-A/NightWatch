"""Console API: response shapes, auth, effect state filters and transitions, queue order, records, proof files."""
import json
import os

import httpx
import pytest

from nightwatch import console_api
from nightwatch.admission import drain_once
from nightwatch.api import app
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch

GH_TOKEN = "ghp_" + "a" * 36


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("NIGHTWATCH_API_KEY", "WEBHOOK_TOKEN", "SLACK_BOT_TOKEN", "EFFECTS_AUTO_AUTHORIZE", "CRON_SECRET",
              "NIGHTWATCH_RATE_LIMIT_PER_MIN", "NIGHTWATCH_SERVERLESS"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
async def client(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", max_per_window=1000))
    app.state.nightwatch = nw
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c, nw
    await nw.wait_for_idle()


async def _incident(db, status="investigated", **cols):
    inc = await db.fetchval("INSERT INTO incidents(status, title, severity) VALUES($1,$2,$3) RETURNING id",
                            status, cols.get("title", "t"), cols.get("severity"))
    run = await db.fetchval("INSERT INTO runs(incident_id, status, heartbeat_at) VALUES($1,'completed',clock_timestamp()) RETURNING id", inc)
    return inc, run


async def _effect(nw, run, inc, target="x"):
    return await nw.effects.create_effect(run, "slack", {"incident_id": inc}, {"channel": "c", "text": "hi"},
                                          incident_id=inc, stable_target=target)


async def test_server_time_shape(client):
    c, _ = client
    body = (await c.get("/api/server-time")).json()
    assert set(body) == {"now", "heartbeat_s", "sweep_dead_after_s", "mode", "mode_label", "window_seconds",
                         "max_per_window", "max_concurrent", "max_per_hour"}
    assert body["mode"] == "scripted" and body["now"].endswith("+00:00")


async def test_incident_list_and_detail_shapes(client):
    c, nw = client
    db = nw.db
    inc, run = await _incident(db)
    await db.execute("UPDATE incidents SET report=$2, summary='s' WHERE id=$1", inc,
                     {"confidence": "high", "markdown": "# r", "ruled_out": ["dns"]})
    await db.execute("INSERT INTO findings(run_id, agent_id, role, status, strength, citations, tool_history) "
                     "VALUES($1,'a1','signal_analyst','succeeded','strong','[\"rec-1\"]'::jsonb,$2)", run,
                     [{"turn": 1, "tool": "logs", "status": "ok", "cached": True, "guard": "soft"},
                      {"turn": 2, "tool": "logs", "status": "refused"}])
    await db.execute("INSERT INTO tool_calls(run_id, incident_id, agent_id, tool, args_hash, ended_at) "
                     "VALUES($1,$2,'a1','logs','h',clock_timestamp())", run, inc)
    await _effect(nw, run, inc)
    await nw.journal.append(run, "note", {"token": GH_TOKEN})

    items = (await c.get("/api/incidents")).json()
    item = next(i for i in items if i["id"] == inc)
    for key in ("opened_at", "last_alert_at", "summary", "confidence", "continuation_count", "unfinished_reason",
                "queue_reason", "reason_text", "queue_position", "suppressed", "run", "rounds", "effects"):
        assert key in item, key
    assert item["confidence"] == "high" and item["queue_position"] is None and item["suppressed"] is None
    assert set(item["run"]) == {"id", "status", "started_at", "heartbeat_at", "stop_reason", "kind"}
    assert item["rounds"] == [{"agent_id": "a1", "role": "signal_analyst", "status": "succeeded", "strength": "strong"}]
    assert set(item["effects"][0]) == {"delivery_id", "kind", "permission", "dispatch", "outcome"}
    assert (await c.get("/api/incidents?status=queued")).json() == []
    assert (await c.get("/api/incidents?status=bogus")).status_code == 400

    d = (await c.get(f"/api/incidents/{inc}")).json()
    assert d["report"]["ruled_out"] == ["dns"] and d["report_markdown"] == "# r"
    hist = d["findings"][0]["tool_history"]
    assert hist[0]["loop_guard"] == "soft" and hist[0]["cached"] and "started_at" in hist[0]
    assert hist[1]["refused"] and "started_at" not in hist[1]          # never reached the gateway: no timestamps
    assert d["effects"][0]["needs_human"] is False and "attempts" in d["effects"][0]
    assert GH_TOKEN not in json.dumps(d["events"])
    last = d["events"][-1]["id"]
    assert (await c.get(f"/api/incidents/{inc}?events_after={last}")).json()["events"] == []

    ev = (await c.get(f"/api/incidents/{inc}/events?after=0&limit=1")).json()
    assert len(ev["events"]) == 1 and ev["last_id"] == ev["events"][0]["id"]
    assert set(ev["events"][0]) == {"id", "ts", "kind", "payload"}
    assert (await c.get(f"/api/incidents/{inc}/events?after={last}")).json() == {"events": [], "last_id": last}
    assert (await c.get("/api/incidents/999999/events")).status_code == 404


async def test_effect_state_filters(client):
    c, nw = client
    inc, run = await _incident(nw.db)
    ids = {}
    for name in ("pending", "unknown", "flagged", "inflight", "done", "final_reject", "retrying"):
        ids[name] = (await _effect(nw, run, inc, name)).delivery_id
    sets = {
        "unknown": "permission='authorized', dispatch='started', outcome='unknown'",
        "flagged": "permission='authorized', dispatch='completed', outcome='rejected', evidence='{\"needs_human\": true}'",
        "inflight": "permission='authorized', dispatch='started', outcome='unobserved'",
        "done": "permission='authorized', dispatch='completed', outcome='succeeded'",
        "final_reject": "permission='authorized', dispatch='completed', outcome='rejected'",
        "retrying": "permission='authorized', dispatch='completed', outcome='rejected', due_at=clock_timestamp()",
    }
    for name, sql in sets.items():
        await nw.db.execute(f"UPDATE effects SET {sql} WHERE delivery_id=$1", ids[name])

    async def state(s):
        r = await c.get(f"/api/effects?state={s}")
        assert r.status_code == 200
        return {e["delivery_id"] for e in r.json()["effects"]}

    assert await state("needs_human") == {ids["unknown"], ids["flagged"]}
    assert await state("pending_approval") == {ids["pending"]}
    assert await state("in_flight") == {ids["inflight"]}
    assert await state("done") == {ids["done"], ids["final_reject"]}
    assert len(await state("all")) == 7
    row = (await c.get("/api/effects?state=needs_human")).json()["effects"][0]
    assert row["incident_id"] == inc and row["incident_title"] == "t" and row["needs_human"] is True
    assert (await c.get("/api/effects?state=nope")).status_code == 400


async def test_effect_transitions_go_through_the_ledger(client):
    c, nw = client
    inc, run = await _incident(nw.db)
    did = (await _effect(nw, run, inc)).delivery_id
    r = await c.post(f"/api/effects/{did}/authorize", json={"by": "alice"})
    assert r.status_code == 200 and r.json()["permission"] == "authorized"
    assert (await c.post(f"/api/effects/{did}/authorize")).status_code == 409       # already authorized
    assert (await c.post(f"/api/effects/{did}/revoke", json={})).status_code == 422
    assert (await c.post(f"/api/effects/{did}/revoke", json={"reason": "  "})).status_code == 422
    # resolve needs an unknown/rejected outcome and a real note
    assert (await c.post(f"/api/effects/{did}/resolve", json={"landed": True, "note": "checked channel"})).status_code == 409
    await nw.db.execute("UPDATE effects SET dispatch='started', outcome='unknown' WHERE delivery_id=$1", did)
    assert (await c.post(f"/api/effects/{did}/resolve", json={"landed": True})).status_code == 422
    assert (await c.post(f"/api/effects/{did}/resolve", json={"landed": True, "note": "ok  "})).status_code == 422
    assert (await c.post(f"/api/effects/{did}/resolve", json={"landed": "yes", "note": "checked channel"})).status_code == 422
    r = await c.post(f"/api/effects/{did}/resolve", json={"landed": True, "note": "checked channel"})
    assert r.status_code == 200 and r.json()["outcome"] == "succeeded"
    assert r.json()["evidence"]["human_resolution"] == "checked channel"
    assert (await c.post(f"/api/effects/{did}/resolve", json={"landed": False, "note": "checked channel"})).status_code == 409
    assert (await c.post(f"/api/effects/{did}/revoke", json={"reason": "no longer wanted"})).status_code == 200
    assert (await c.post(f"/api/effects/{did}/revoke", json={"reason": "again"})).status_code == 409
    assert (await c.post("/api/effects/nope/authorize")).status_code == 404


async def test_queue_positions_follow_drain_order(client):
    c, nw = client
    db = nw.db
    ids = {}
    for name, sev, attempts in (("low_old", "low", 0), ("crit_retry", "critical", 1), ("crit", "critical", 0),
                                ("unknown", None, 0), ("high", "high", 0)):
        ids[name] = await db.fetchval(
            "INSERT INTO incidents(status, severity, title, start_attempts, queue_reason, queued_at) "
            "VALUES('queued',$1,$2,$3,'queue_ahead',clock_timestamp()) RETURNING id", sev, name, attempts)
    body = (await c.get("/api/queue")).json()
    order = [q["title"] for q in body["queued"]]
    assert order == ["crit", "crit_retry", "high", "low_old", "unknown"]
    assert [q["position"] for q in body["queued"]] == [1, 2, 3, 4, 5]
    assert body["queued"][0]["reason_text"]
    assert set(body["budget"]) == {"window_used", "window_limit", "window_seconds", "concurrent_used",
                                   "concurrent_limit", "hour_used", "hour_limit"}
    listed = {i["id"]: i["queue_position"] for i in (await c.get("/api/incidents?status=queued")).json()}
    assert listed[ids["crit"]] == 1 and listed[ids["unknown"]] == 5
    # The drain starts exactly the incident shown at position 1.
    started = []

    async def start(incident_id, request):
        started.append(incident_id)
    await drain_once(db, nw.settings.replace(max_dispatches_per_pass=1), start_run=start)
    assert started == [ids["crit"]]
    assert [q["title"] for q in (await c.get("/api/queue")).json()["queued"]][0] == "crit_retry"


async def test_records_resolve_citations_redacted_and_404(client):
    c, nw = client
    inc, run = await _incident(nw.db)
    other, other_run = await _incident(nw.db)
    out = json.dumps({"results": [{"id": "rec-1", "line": f"login with {GH_TOKEN}"}, {"id": "rec-2", "line": "x"}]})
    await nw.db.execute("INSERT INTO tool_calls(run_id, incident_id, agent_id, tool, args_hash, output_excerpt) "
                        "VALUES($1,$2,'a','search_logs','h',$3)", run, inc, out)
    await nw.db.execute("INSERT INTO tool_calls(run_id, incident_id, agent_id, tool, args_hash, output_excerpt) "
                        "VALUES($1,$2,'a','get_events','h',$3)", other_run, other, '{"items": [{"id": "rec-9"')  # truncated
    r = await c.get(f"/api/incidents/{inc}/records/rec-1")
    assert r.status_code == 200
    body = r.json()
    assert body["record_id"] == "rec-1" and body["source"] == "tool_call:search_logs"
    assert GH_TOKEN not in body["excerpt"] and "REDACTED" in body["excerpt"] and "rec-2" not in body["excerpt"]
    assert len(body["excerpt"]) <= 2000
    assert (await c.get(f"/api/incidents/{inc}/records/rec-3")).status_code == 404
    assert (await c.get(f"/api/incidents/{inc}/records/rec")).status_code == 404           # substring, not an id
    assert (await c.get(f"/api/incidents/{inc}/records/rec-9")).status_code == 404         # another incident's record
    assert (await c.get(f"/api/incidents/{other}/records/rec-9")).json()["source"] == "tool_call:get_events"
    assert (await c.get("/api/incidents/999999/records/rec-1")).status_code == 404


async def test_feedback_is_idempotent(client):
    c, nw = client
    await nw.db.execute("TRUNCATE incident_feedback")       # not part of the shared per-test reset
    inc, _ = await _incident(nw.db)
    r1 = await c.post(f"/api/incidents/{inc}/feedback", json={"kind": "acknowledge", "note": "thanks"})
    r2 = await c.post(f"/api/incidents/{inc}/feedback", json={"kind": "acknowledge"})
    assert (r1.json(), r2.json()) == ({"recorded": True}, {"recorded": False})
    assert (await c.post(f"/api/incidents/{inc}/feedback", json={"kind": "other"})).status_code == 422
    assert (await c.post("/api/incidents/999999/feedback", json={"kind": "acknowledge"})).status_code == 404


async def test_suppressed_alerts_and_maintenance_crud(client):
    c, nw = client
    win = {"matcher": {"service": "db"}, "starts_at": "2026-01-01T00:00:00Z", "ends_at": "2099-01-01T00:00:00Z",
           "reason": "planned upgrade"}
    created = (await c.post("/api/maintenance", json=win)).json()
    assert created["kind"] == "maintenance"
    assert [m["id"] for m in (await c.get("/api/maintenance")).json()] == [created["id"]]
    await nw.db.execute("INSERT INTO alerts(source, source_alert_id, title, service, fingerprint, correlation) "
                        "VALUES('x','a1','disk full','db','fp1',$1)",
                        {"decision": "suppressed", "suppressed": f"maintenance:{created['id']}"})
    rows = (await c.get("/api/suppressed")).json()
    assert rows[0]["rule"] == "maintenance" and rows[0]["id"] == created["id"] and rows[0]["reason"] == "planned upgrade"
    assert set(rows[0]) == {"alert_id", "received_at", "title", "service", "rule", "id", "reason"}
    assert (await c.delete(f"/api/maintenance/{created['id']}")).json() == {"deleted": True}
    assert (await c.delete(f"/api/maintenance/{created['id']}")).status_code == 404


async def test_lab_results_read_fixed_files_only(client, tmp_path, monkeypatch):
    c, _ = client
    (tmp_path / "lab").mkdir()
    (tmp_path / "chaos").mkdir()
    (tmp_path / "soak").mkdir()
    (tmp_path / "lab" / "baseline.scripted.json").write_text('{"scenarios": []}', encoding="utf-8")
    (tmp_path / "lab" / "baseline.scripted.wire.json").write_text("not json", encoding="utf-8")
    (tmp_path / "soak" / "RESULTS.json").write_text(json.dumps({"note": f"key {GH_TOKEN}"}), encoding="utf-8")
    (tmp_path / "chaos" / "RESULTS.md").write_text(
        "# Chaos\n\n| Phase | Final outcome | Result |\n|---|---|---|\n| killed | succeeded | pass |\n\n1/1 passed.\n",
        encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.json"
    outside.write_text('{"secret": "outside"}', encoding="utf-8")
    try:
        os.symlink(outside, tmp_path / "lab" / "results.json")
    except (OSError, NotImplementedError):
        pass                                                      # no symlink privilege: the file is simply absent
    monkeypatch.setattr(console_api, "REPO_DIR", tmp_path)
    body = (await c.get("/api/lab/results")).json()
    assert body["scripted"] == {"direct": {"scenarios": []}, "wire": None}
    assert body["real"] is None                                   # absent, or a link that escapes the repo
    assert body["chaos"] == [{"phase": "killed", "final_outcome": "succeeded", "result": "pass"}]
    assert GH_TOKEN not in json.dumps(body["soak"])


async def test_protected_mode_requires_key_on_every_console_route(db, fixtures_dir, monkeypatch):
    monkeypatch.setenv("NIGHTWATCH_API_KEY", "k3y")
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir)))
    app.state.nightwatch = nw
    inc, run = await _incident(db)
    did = (await _effect(nw, run, inc)).delivery_id
    routes = [("get", "/api/server-time"), ("get", "/api/incidents"), ("get", f"/api/incidents/{inc}"),
              ("get", f"/api/incidents/{inc}/events"), ("get", f"/api/incidents/{inc}/records/r"),
              ("post", f"/api/incidents/{inc}/feedback"), ("get", "/api/effects"), ("get", "/api/suppressed"),
              ("post", f"/api/effects/{did}/authorize"), ("post", f"/api/effects/{did}/revoke"),
              ("post", f"/api/effects/{did}/resolve"), ("get", "/api/queue"), ("get", "/api/lab/results"),
              ("get", "/api/maintenance"), ("post", "/api/maintenance"), ("get", "/api/tick")]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for method, path in routes:
            assert (await c.request(method.upper(), path)).status_code == 401, path
        assert (await c.get("/api/effects", headers={"X-API-Key": "k3y"})).status_code == 200
        # static console files stay open (they hold no data); a missing asset is a plain 404
        for path in ("/", "/ui/", "/ui/index.html"):
            r = await c.get(path)
            assert r.status_code == 200 and "<html" in r.text.lower(), path
        assert (await c.get("/css/missing.css")).status_code == 404
        assert (await c.get("/js/missing.js")).status_code == 404
        for path in ("/ui/../schema.sql", "/ui/%2e%2e/schema.sql", "/ui/..%2fschema.sql", "/css/%2e%2e/%2e%2e/schema.sql"):
            r = await c.get(path)
            assert r.status_code in (401, 404) and "CREATE TABLE" not in r.text, path

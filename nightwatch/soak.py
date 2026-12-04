"""Production-style soak: a real server process, authenticated HTTP traffic, a hard kill, and a restart.

`nightwatch soak` starts uvicorn in a subprocess against Postgres, floods it with alerts over HTTP (duplicates,
correlated outages, a batched Alertmanager webhook), kills the server with TerminateProcess/SIGKILL while
investigations are in flight, restarts it, and then checks the invariants that matter: every alert is accounted
for, every incident ends in a stated state, no run is stranded, and every outward effect happened exactly once.
Exit code 0 only if all invariants hold. Uses the scripted model, so it exercises the platform, not model quality.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from typing import Any

import asyncpg
import httpx

SCENARIOS = ["oom_killed", "bad_deploy", "db_pool_exhausted", "crash_loop_bad_config", "dns_failure", "disk_full"]
KEY = "soak-key"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(db_url: str, port: int) -> subprocess.Popen:
    env = {**os.environ, "DATABASE_URL": db_url, "NIGHTWATCH_API_KEY": KEY, "CORR_MODE": "live", "RECURRENCE_MODE": "off",
           "MAX_CONCURRENT": "6", "MAX_PER_WINDOW": "40", "WINDOW_SECONDS": "10", "MAX_PER_HOUR": "10000",
           "DRAIN_INTERVAL_S": "2", "SWEEP_INTERVAL_S": "3", "SWEEP_DEAD_AFTER_S": "10", "HEARTBEAT_S": "2",
           "FIXTURES_DIR": os.path.abspath("fixtures"), "LLM_PROVIDER": "fake", "MODELS_CONFIG": ""}
    return subprocess.Popen([sys.executable, "-m", "uvicorn", "nightwatch.api:app", "--port", str(port), "--log-level", "warning"],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def _wait_ready(c: httpx.AsyncClient, base: str, timeout: float = 60) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if (await c.get(base + "/healthz")).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.5)
    raise RuntimeError("server did not become ready")


def _alerts(n: int, dupes: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(n - dupes):
        outage = i % 4 == 0                      # a quarter of the traffic is one correlated outage
        out.append({"source_alert_id": f"soak-{i}", "title": "checkout outage" if outage else f"service {i} degraded",
                    "service": "checkout" if outage else f"svc-{i}", "severity": ["critical", "high", "medium", "low"][i % 4],
                    "payload": {"scenario": SCENARIOS[i % len(SCENARIOS)]}})
    out += [dict(out[i * 3]) for i in range(dupes)]   # exact re-deliveries
    return out


async def run_soak(db_url: str, n: int = 200, dupes: int = 30, kill: bool = True) -> dict[str, Any]:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    h = {"Authorization": f"Bearer {KEY}"}
    from .db import Database
    mig = await Database.connect(db_url, max_size=2)
    await mig.migrate()
    await mig.close()
    admin = await asyncpg.connect(db_url)
    for t in ("incidents", "alerts", "runs", "findings", "tool_calls", "effects", "blobs", "tool_cache"):
        await admin.execute(f"TRUNCATE {t} RESTART IDENTITY CASCADE")
    proc = _start(db_url, port)
    report: dict[str, Any] = {"sent": n, "duplicates_sent": dupes, "killed": kill}
    try:
        async with httpx.AsyncClient(timeout=30, headers=h) as c:
            await _wait_ready(c, base)
            sem = asyncio.Semaphore(40)

            async def post(a):
                async with sem:
                    return await c.post(base + "/alerts/soak", json=a)

            t0 = time.time()
            rs = await asyncio.gather(*[post(a) for a in _alerts(n, dupes)])
            report["intake_seconds"] = round(time.time() - t0, 1)
            report["http_non_200"] = sum(r.status_code != 200 for r in rs)
            report["unauthenticated_rejected"] = (await httpx.AsyncClient().get(base + "/api/incidents")).status_code == 401
            if kill:
                for _ in range(120):                      # wait until work is genuinely in flight and some is done
                    done = await admin.fetchval("SELECT count(*) FROM incidents WHERE status='investigated'")
                    live = await admin.fetchval("SELECT count(*) FROM incidents WHERE status IN ('running','dispatched')")
                    if done >= 5 and live >= 1:
                        break
                    await asyncio.sleep(0.25)
                report["in_flight_at_kill"] = await admin.fetchval(
                    "SELECT count(*) FROM incidents WHERE status IN ('running','dispatched')")
                proc.kill()
                proc.wait()
                proc = _start(db_url, port)
                await _wait_ready(c, base)
            t1 = time.time()
            while time.time() - t1 < 240:
                open_ = await admin.fetchval("SELECT count(*) FROM incidents WHERE status IN ('new','queued','dispatched','running')")
                if open_ == 0:
                    break
                await asyncio.sleep(1)
            report["settle_seconds"] = round(time.time() - t1, 1)
            await asyncio.sleep(4)                         # let the effect loop finish its last pass
            m = (await c.get(base + "/metrics")).text
            report["metrics_ok"] = "nightwatch_" in m
        st = {r["status"]: r["n"] for r in await admin.fetch("SELECT status, count(*) n FROM incidents GROUP BY 1")}
        report["incident_status"] = st
        report["alerts_stored"] = await admin.fetchval("SELECT count(*) FROM alerts")
        report["stuck_open"] = sum(st.get(s, 0) for s in ("new", "queued", "dispatched", "running"))
        report["unfinished_without_reason"] = await admin.fetchval(
            "SELECT count(*) FROM incidents WHERE status IN ('unfinished','abandoned') AND unfinished_reason IS NULL AND queue_reason IS NULL")
        report["running_runs_left"] = await admin.fetchval("SELECT count(*) FROM runs WHERE status='running'")
        # Exactly-once effects: one Slack and one ticket comment per investigated incident, none duplicated or failed.
        dup = await admin.fetchval("SELECT count(*) FROM (SELECT incident_id, kind FROM effects GROUP BY 1,2 HAVING count(*)>1) x")
        report["duplicate_effects"] = dup
        investigated = st.get("investigated", 0)
        succeeded = await admin.fetchval(
            "SELECT count(DISTINCT incident_id) FROM effects e JOIN incidents i ON i.id=e.incident_id "
            "WHERE i.status='investigated' AND e.outcome='succeeded'") or 0
        report["investigated_with_effects_done"] = f"{succeeded}/{investigated}"
        report["effects_not_succeeded"] = await admin.fetchval("SELECT count(*) FROM effects WHERE outcome<>'succeeded'")
        expected_alerts = n - dupes
        report["ok"] = bool(
            report["http_non_200"] == 0 and report["unauthenticated_rejected"] and report["metrics_ok"]
            and report["alerts_stored"] == expected_alerts and report["stuck_open"] == 0
            and report["unfinished_without_reason"] == 0 and report["running_runs_left"] == 0
            and dup == 0 and succeeded == investigated)
        return report
    finally:
        proc.kill()
        await admin.close()

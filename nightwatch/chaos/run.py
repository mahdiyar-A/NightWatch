"""`nightwatch chaos`: real process kills against the effect ledger, with measured results."""
from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import time
from dataclasses import dataclass

import httpx
import uvicorn

from ..db import Database
from ..effects import EffectExecutor, SlackEffects
from ..effects.clients import SlackWebClient
from .slack_mock import build_app

PHASES = {
    # response lost, effect landed: the server committed, we die waiting for the reply
    "killed_after_server_commit": {"before": 0.0, "after": 60.0, "wait_for": "message"},
    # response lost, effect did not land: we die while the request is still in flight
    "killed_before_server_commit": {"before": 60.0, "after": 0.0, "wait_for": "started"},
}


@dataclass
class Trial:
    phase: str
    run_id: int
    messages: int
    outcome: str
    attempts: int
    lookups: int
    recovered_s: float

    @property
    def ok(self) -> bool:
        return self.messages == 1 and self.outcome == "succeeded"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def run_chaos(db_url: str, trials: int = 3) -> list[Trial]:
    db = await Database.connect(db_url, max_size=8)
    await db.migrate()
    app = build_app(db)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    serving = asyncio.create_task(server.serve())   # same loop as the DB pool (asyncpg pools are loop-bound)
    http = httpx.AsyncClient(timeout=5)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            await http.get(base + "/conversations.history", params={"channel": "x"})
            break
        except Exception:
            await asyncio.sleep(0.1)
    results: list[Trial] = []
    run_id = int(time.time()) % 10_000_000
    try:
        for i in range(trials):
            for phase, cfg in PHASES.items():
                run_id += 1
                await db.execute("DELETE FROM chaos_slack_messages")
                await http.post(base + "/chaos/config", json={"before": cfg["before"], "after": cfg["after"]})
                worker = subprocess.Popen([sys.executable, "-m", "nightwatch.chaos.worker", "--db", db_url,
                                           "--slack", base, "--run-id", str(run_id)])
                deadline = time.time() + 30
                while time.time() < deadline:
                    if cfg["wait_for"] == "message":
                        n = await db.fetchval("SELECT count(*) FROM chaos_slack_messages")
                        hit = n >= 1
                    else:
                        hit = (await db.fetchval("SELECT count(*) FROM effects WHERE run_id=$1 AND dispatch='started'",
                                                 run_id)) >= 1
                    if hit:
                        break
                    await asyncio.sleep(0.05)
                worker.kill()          # TerminateProcess/SIGKILL: no cleanup code runs
                worker.wait()
                await http.post(base + "/chaos/config", json={"before": 0, "after": 0})   # the server is healthy again
                # Recovery: a brand-new process-equivalent (fresh executor) reconciles then, if proven absent, retries.
                api = SlackWebClient("xoxb-chaos", base_url=base, timeout_s=15)
                ex = EffectExecutor(db, [SlackEffects(api)], inflight_stale_s=0)
                t0 = time.time()
                outcome = ""
                while time.time() - t0 < 120:
                    await ex.recover_in_flight()
                    await ex.run_pending()
                    row = await db.fetchrow("SELECT outcome, attempts, lookups FROM effects WHERE run_id=$1", run_id)
                    outcome = row["outcome"]
                    if outcome == "succeeded":
                        break
                    await asyncio.sleep(0.5)   # rejected -> retried by run_pending once its backoff is due
                row = await db.fetchrow("SELECT outcome, attempts, lookups FROM effects WHERE run_id=$1", run_id)
                n = await db.fetchval("SELECT count(*) FROM chaos_slack_messages")
                results.append(Trial(phase, run_id, n, row["outcome"], row["attempts"], row["lookups"], time.time() - t0))
    finally:
        server.should_exit = True
        await serving
        await http.aclose()
        await db.close()
    return results


def to_markdown(results: list[Trial]) -> str:
    lines = ["# Chaos run: worker killed mid-delivery", "",
             "Each row is one real process kill (the worker is terminated while a Slack post is in flight), "
             "followed by recovery on a fresh executor. A trial passes only if exactly one message exists "
             "and the ledger says `succeeded`.", "",
             "| Phase | Messages in channel | Final outcome | Attempts | Lookups | Recovery (s) | Result |",
             "|---|---|---|---|---|---|---|"]
    for t in results:
        lines.append(f"| {t.phase} | {t.messages} | {t.outcome} | {t.attempts} | {t.lookups} | {t.recovered_s:.1f} | "
                     f"{'pass' if t.ok else 'FAIL'} |")
    lines += ["", f"{sum(t.ok for t in results)}/{len(results)} trials passed."]
    return "\n".join(lines) + "\n"

"""T10: a real worker process is killed mid-run. The sweeper fails the run within sweep_dead_after_s,
the incident shows unfinished/interrupted, and a user-requested continuation finishes the job
without repeating a call that already completed (compared by tool_calls.args_hash)."""
import subprocess
import sys
import time
from pathlib import Path

from nightwatch.config import Settings
from nightwatch.liveness import EvidenceReplayGateway, prior_evidence, request_continuation, sweep_once
from nightwatch.providers import ProviderRegistry
from nightwatch.providers.base import CallContext, ToolResult, ToolSpec
from nightwatch.providers.simple_gateway import SimpleGateway
from nightwatch.util import args_hash
from test_liveness_helpers import inc_row, make_run, run_row

ROOT = Path(__file__).resolve().parent.parent
S = Settings().replace(heartbeat_s=0.1, stall_idle_s=300, sweep_dead_after_s=1.0, sweep_interval_s=0.1)

WORKER = r'''
import asyncio, sys
from nightwatch.config import Settings
from nightwatch.db import Database
from nightwatch.liveness import ProgressTracker, run_watched
from nightwatch.providers.base import CallContext, ToolResult, ToolSpec
from nightwatch.providers import ProviderRegistry
from nightwatch.providers.simple_gateway import SimpleGateway

url, run_id, inc_id = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
S = Settings().replace(heartbeat_s=0.1, stall_idle_s=300)

class P:
    name = "p"
    tools = [ToolSpec("logs_query", "logs", {"type": "object"}, "logs")]
    async def call(self, tool, args, ctx):
        return ToolResult('{"success": true, "records": [{"id": "log-1"}]}')

async def main():
    db = await Database.connect(url, min_size=1, max_size=3)
    tracker = ProgressTracker(S)
    gw = SimpleGateway(ProviderRegistry([P()]))
    async def investigate():
        ctx = CallContext(run_id=run_id, incident_id=inc_id, agent_id="a1", role="generalist", db=db, progress=tracker)
        await gw.call(ctx, "logs_query", {"service": "api", "q": "oom"})   # completes and is recorded
        print("READY", flush=True)
        await asyncio.sleep(600)                                           # mid-run when killed
    await run_watched(investigate(), db=db, settings=S, run_id=run_id, tracker=tracker)

asyncio.run(main())
'''


class _P:
    name = "p"
    tools = [ToolSpec("logs_query", "logs", {"type": "object"}, "logs")]

    async def call(self, tool, args, ctx):
        return ToolResult('{"success": true, "records": [{"id": "log-1"}]}')


async def test_killed_worker_is_swept_and_continuation_does_not_repeat_calls(db, database_url, tmp_path):
    inc, run = await make_run(db, heartbeat_age_s=None)
    script = tmp_path / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script), database_url, str(run), str(inc)], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**__import__("os").environ, "PYTHONPATH": str(ROOT)})
    try:
        line = proc.stdout.readline()          # blocks until the child has recorded a call
        assert line.strip() == "READY", proc.stderr.read() if proc.poll() is not None else line
        deadline = time.time() + 5
        while time.time() < deadline and (await run_row(db, run))["heartbeat_at"] is None:
            time.sleep(0.05)
        time.sleep(0.4)                         # let a few beats land
        r = await run_row(db, run)
        assert r["status"] == "running" and r["heartbeat_at"] is not None and r["worker_id"]
        assert (await sweep_once(db, S)).total == 0          # alive: not swept

        proc.kill()                                          # simulate the worker process dying mid-run
        proc.wait(timeout=10)
        killed_at = time.monotonic()
        await_swept = None
        while time.monotonic() - killed_at < 6 and await_swept is None:
            time.sleep(0.1)
            res = await sweep_once(db, S)
            if run in res.interrupted:
                await_swept = time.monotonic() - killed_at
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close(); proc.stderr.close()

    assert await_swept is not None, "sweeper did not reclaim the killed worker"
    assert await_swept < S.sweep_dead_after_s + 1.5          # within the dead-after window (plus poll slack)
    r, i = await run_row(db, run), await inc_row(db, inc)
    assert (r["status"], r["stop_reason"]) == ("failed", "interrupted")
    assert (i["status"], i["unfinished_reason"]) == ("unfinished", "interrupted")   # what the console shows

    # --- user asks to continue (never automatic) ---
    await db.execute("UPDATE incidents SET report=$2 WHERE id=$1", inc,
                     {"markdown": "# Partial\n## Hypotheses\n- OOM\n## Not checked\n- ticket history\n"})
    old = {x["args_hash"] for x in await db.fetch("SELECT args_hash FROM tool_calls WHERE run_id=$1", run)}
    assert old == {args_hash("logs_query", {"service": "api", "q": "oom"})}
    seen = {}

    async def start(req):
        run2 = await db.fetchval("INSERT INTO runs(incident_id, kind) VALUES($1,'continuation') RETURNING id",
                                 req.incident_id)
        gw = EvidenceReplayGateway(SimpleGateway(ProviderRegistry([_P()])), req.prior_calls)
        ctx = CallContext(run_id=run2, incident_id=req.incident_id, agent_id="c1", role="generalist", db=db)
        await gw.call(ctx, "logs_query", {"service": "api", "q": "oom"})            # repeat: replayed
        await gw.call(ctx, "logs_query", {"service": "api", "q": "ticket history"})  # open item: executed
        seen.update(run2=run2, replayed=gw.replayed, prompt=req.prompt)

    req = await request_continuation(db, inc, S, start)
    assert req.continuation_no == 1 and "Not checked" in req.prompt and "ticket history" in req.prompt
    assert seen["replayed"] == 1
    new = {x["args_hash"] for x in await db.fetch("SELECT args_hash FROM tool_calls WHERE run_id=$1", seen["run2"])}
    assert len(new) == 1 and not (new & old)                 # nothing completed was executed again
    assert (await inc_row(db, inc))["continuation_count"] == 1

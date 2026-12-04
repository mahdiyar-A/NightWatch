"""Regression: an ended run gets no more tool calls (abandoned tasks), and expired tool-cache rows
are purged instead of accumulating forever."""
from __future__ import annotations

from nightwatch import metrics
from nightwatch.config import Settings
from nightwatch.gateway import Gateway
from nightwatch.gateway.cache import PURGE_EVERY, ToolCache
from nightwatch.llm import FakeLLM
from nightwatch.providers.base import CallContext, ProviderRegistry, ToolResult, ToolSpec


class Prov:
    name = "p"

    def __init__(self):
        self.tools = [ToolSpec("read_logs", "read logs", {"type": "object", "properties": {}}, "logs")]
        self.calls = 0

    async def call(self, tool, args, ctx):
        self.calls += 1
        return ToolResult("ok")


async def _run(db, status: str) -> tuple[int, int]:
    inc = await db.fetchval("INSERT INTO incidents(status) VALUES('running') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id, status) VALUES($1,$2) RETURNING id", inc, status)
    return inc, run


async def test_calls_for_an_ended_run_are_refused(db, journal):
    prov = Prov()
    gw = Gateway(ProviderRegistry([prov]), FakeLLM(), db, Settings())
    inc, live = await _run(db, "running")
    _, dead = await _run(db, "failed")
    ok = await gw.call(CallContext(run_id=live, incident_id=inc, agent_id="a", role="logs", db=db), "read_logs", {})
    assert not ok.refused and prov.calls == 1
    r = await gw.call(CallContext(run_id=dead, incident_id=inc, agent_id="a", role="logs", db=db), "read_logs", {})
    assert r.refused and r.meta["layer"] == "run_guard" and prov.calls == 1
    assert metrics.get("safety_blocks", layer="run_guard") == 1


async def test_expired_cache_rows_are_purged(db):
    _, run = await _run(db, "running")
    cache = ToolCache(db, ttl_s=3600)
    await db.execute("INSERT INTO tool_cache(key, run_id, value, expires_at)"
                     " SELECT 'old:' || g, $1, '{}'::jsonb, clock_timestamp() - interval '1 hour'"
                     " FROM generate_series(1, 30) g", run)
    await cache.put(run, "k", {"content": "x"})                 # first put triggers a purge
    assert await db.fetchval("SELECT count(*) FROM tool_cache WHERE key LIKE 'old:%'") == 0
    assert await cache.get(run, "k") == {"content": "x"}
    assert PURGE_EVERY > 1

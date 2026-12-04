"""12 simultaneous incidents with a concurrency cap of 3: all finish, the cap is never exceeded."""
import asyncio

from nightwatch.config import Settings
from nightwatch.lab import load_all
from nightwatch.orchestrator import NightWatch


async def test_cap_respected_and_everything_finishes(db, fixtures_dir):
    s = Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", corr_mode="off",
                 max_concurrent=3, max_per_window=100, max_per_hour=1000, drain_interval_s=1)
    nw = NightWatch(db, s)
    await nw.start()
    try:
        for i, sc in enumerate(load_all(fixtures_dir)):
            await nw.ingest("test", {"source_alert_id": f"c{i}", "title": f"{sc.name} outage {i}",
                                     "service": f"svc-{i}", "severity": "high", "payload": {"scenario": sc.name}})
        peak = 0
        for _ in range(240):
            running = await db.fetchval("SELECT count(*) FROM incidents WHERE status IN ('dispatched','running')")
            peak = max(peak, running)
            done = await db.fetchval("SELECT count(*) FROM incidents WHERE status IN ('investigated','unfinished','abandoned')")
            if done == 12:
                break
            await asyncio.sleep(0.5)
        assert peak <= 3, peak
        assert await db.fetchval("SELECT count(*) FROM incidents WHERE status='investigated'") == 12
    finally:
        await nw.stop()

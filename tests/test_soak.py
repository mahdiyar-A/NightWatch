"""Platform soak with a real server process, a hard kill and a restart (smaller than the CLI default)."""
from nightwatch.soak import run_soak


async def test_flood_kill_restart_invariants(database_url):
    r = await run_soak(database_url, n=60, dupes=10, kill=True)
    assert r["ok"], r
    assert r["alerts_stored"] == 50 and r["stuck_open"] == 0 and r["duplicate_effects"] == 0

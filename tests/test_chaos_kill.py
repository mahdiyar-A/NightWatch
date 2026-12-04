"""Real subprocess kill during Slack delivery: exactly one message, ledger says succeeded."""
from nightwatch.chaos.run import run_chaos


async def test_worker_kill_never_duplicates_or_loses(database_url):
    results = await run_chaos(database_url, trials=1)
    assert len(results) == 2
    for t in results:
        assert t.messages == 1, t
        assert t.outcome == "succeeded", t
    by = {t.phase: t for t in results}
    assert by["killed_after_server_commit"].attempts == 1      # found by lookup, not resent
    assert by["killed_before_server_commit"].attempts == 2     # proven absent, then retried

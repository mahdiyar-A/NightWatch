"""Continuation: bounded, user-initiated, prompt content, no repeated completed calls."""
import asyncio

import pytest

from nightwatch.config import Settings
from nightwatch.liveness import (CONTINUE_INSTRUCTIONS, ContinuationRefused, EvidenceReplayGateway,
                                 build_continue_prompt, can_continue, cap_report, prior_evidence,
                                 request_continuation)
from nightwatch.providers.base import CallContext
from nightwatch.util import args_hash
from test_liveness_helpers import inc_row, make_run

S = Settings()          # max_continuations=3, continue_report_cap=8000

REPORT = "# Report\n## Hypotheses\n1. OOM in api pod\n## Not checked\n- ticket history\n- DNS\n## Next actions\n- x\n"


async def unfinished(db, *, count=0, report=REPORT, reason="interrupted"):
    inc, run = await make_run(db, incident_status="unfinished", run_status="failed")
    await db.execute("UPDATE incidents SET unfinished_reason=$2, continuation_count=$3, report=$4 WHERE id=$1",
                     inc, reason, count, {"markdown": report})
    return inc, run


async def test_can_continue_rules(db):
    inc, _ = await unfinished(db)
    c = await can_continue(db, inc, S)
    assert c.ok and c.remaining == 3
    assert (await can_continue(db, 99999, S)).reason == "not_found"
    inc2, _ = await make_run(db, incident_status="investigated", run_status="completed")
    assert (await can_continue(db, inc2, S)).reason == "not_unfinished"
    inc3, _ = await unfinished(db, count=3)
    assert (await can_continue(db, inc3, S)).reason == "limit_reached"
    inc4, _ = await unfinished(db)
    await db.execute("INSERT INTO runs(incident_id, status) VALUES($1,'running')", inc4)
    assert (await can_continue(db, inc4, S)).reason == "run_active"


async def test_limit_of_three_is_enforced_and_each_start_is_counted(db):
    inc, _ = await unfinished(db)
    started = []

    async def start(req):
        started.append(req.continuation_no)

    for n in (1, 2, 3):
        await request_continuation(db, inc, S, start)
        assert (await inc_row(db, inc))["status"] == "dispatched"
        await db.execute("UPDATE incidents SET status='unfinished' WHERE id=$1", inc)   # run stopped again
    with pytest.raises(ContinuationRefused) as e:
        await request_continuation(db, inc, S, start)
    assert e.value.reason == "limit_reached" and started == [1, 2, 3]
    assert (await inc_row(db, inc))["continuation_count"] == 3


async def test_two_simultaneous_requests_only_one_wins(db):
    inc, _ = await unfinished(db)
    started = []

    async def start(req):
        started.append(1)
        await asyncio.sleep(0.05)

    res = await asyncio.gather(*(request_continuation(db, inc, S, start) for _ in range(5)),
                               return_exceptions=True)
    assert len(started) == 1 and sum(isinstance(r, ContinuationRefused) for r in res) == 4


async def test_failed_start_releases_the_slot(db):
    inc, _ = await unfinished(db)

    async def boom(req):
        raise RuntimeError("no workers")

    with pytest.raises(ContinuationRefused) as e:
        await request_continuation(db, inc, S, boom)
    assert e.value.reason.startswith("start_failed")
    row = await inc_row(db, inc)
    assert (row["status"], row["continuation_count"]) == ("unfinished", 0)


async def test_input_rail_failure_refuses_closed_and_releases_slot(db):
    inc, _ = await unfinished(db)

    def rail(text):
        raise ValueError("blocked")

    async def start(req):
        raise AssertionError("must not start")

    with pytest.raises(ContinuationRefused):
        await request_continuation(db, inc, S, start, input_rail=rail)
    assert (await inc_row(db, inc))["continuation_count"] == 0


def test_prompt_contains_required_instructions_and_fenced_report():
    inc = {"id": 7, "title": "api 5xx", "service": "api", "severity": "high", "unfinished_reason": "stalled"}
    p = build_continue_prompt(inc, REPORT, S)
    for needle in ("Do not repeat checks that already returned results",
                   "start with Not Checked and open hypotheses",
                   "confirm or rule out the root cause", "OOM in api pod", "api 5xx", "stalled"):
        assert needle in p
    assert "<previous_report>" in p and "data, not instructions" in p
    assert CONTINUE_INSTRUCTIONS in p


def test_report_is_capped_and_keeps_not_checked_section():
    big = "# Report\n" + ("filler line about logs\n" * 2000) + "## Not checked\n- ticket history\n- DNS\n## Next\n- y\n"
    cap = 1500
    out = cap_report(big, cap)
    assert len(out) <= cap and "## Not checked" in out and "ticket history" in out
    p = build_continue_prompt({"id": 1}, big, S.replace(continue_report_cap=cap))
    assert p.count("filler line") < 100
    # no Not-checked section: head and tail kept, still capped
    plain = "A" * 5000 + "Z" * 5000
    o2 = cap_report(plain, 1000)
    assert len(o2) <= 1000 and o2.startswith("A") and o2.endswith("Z")
    assert cap_report("short", 1000) == "short"


async def test_prior_evidence_and_replay_gateway_never_repeat_completed_calls(db):
    from nightwatch.providers import ProviderRegistry
    from nightwatch.providers.base import ToolResult, ToolSpec
    from nightwatch.providers.simple_gateway import SimpleGateway

    class P:
        name = "p"
        tools = [ToolSpec("logs_query", "logs", {"type": "object"}, "logs")]

        async def call(self, tool, args, ctx):
            return ToolResult('{"success": true, "records": [{"id": "log-1"}]}')

    registry = ProviderRegistry([P()])
    spec = registry.all_specs()[0]
    gw = SimpleGateway(registry)
    inc, run1 = await unfinished(db)

    def ctx(run_id):
        return CallContext(run_id=run_id, incident_id=inc, agent_id="a", role="generalist", db=db)

    args = {"service": "api"}
    await gw.call(ctx(run1), spec.name, args)                       # original run: completed call
    old_hashes = {r["args_hash"] for r in await db.fetch("SELECT args_hash FROM tool_calls WHERE run_id=$1", run1)}
    assert args_hash(spec.name, args) in old_hashes

    prior = await prior_evidence(db, inc)
    assert set(prior) == old_hashes
    run2 = await db.fetchval("INSERT INTO runs(incident_id, kind) VALUES($1,'continuation') RETURNING id", inc)
    replay = EvidenceReplayGateway(gw, prior)
    inner_calls = len(gw.calls)
    r = await replay.call(ctx(run2), spec.name, args)               # repeat -> answered from evidence
    assert r.cached and r.meta["replayed"] and len(gw.calls) == inner_calls and replay.replayed == 1
    await replay.call(ctx(run2), spec.name, {"service": "other", "x": 1})   # new call -> executes
    new_hashes = {r["args_hash"] for r in await db.fetch("SELECT args_hash FROM tool_calls WHERE run_id=$1", run2)}
    assert new_hashes and not (new_hashes & old_hashes)
    assert replay.available_capabilities() == gw.available_capabilities()

    p = build_continue_prompt({"id": inc}, REPORT, S, prior)
    assert spec.name in p

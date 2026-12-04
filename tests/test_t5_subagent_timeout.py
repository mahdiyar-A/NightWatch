"""T5: the timeout race, hung tools, forced finish at the deadline, never-finishing model, cancellation."""
import asyncio
import time

import pytest
from test_t4_support import VALID_BODY, WINDOW, HangingProvider, doc_meta, make_env, role

from nightwatch.agents import subagent
from nightwatch.agents.subagent import TERMINAL_TOOL, run_subagent
from nightwatch.llm import FakeLLM, text_response, tool_response
from nightwatch.models import SubAgentInput
from nightwatch.providers import FixtureProvider, ToolSpec
from test_t4_support import ROOT

HANG_SPEC = ToolSpec("hung_tool", "never returns", {"type": "object", "properties": {}}, "logs", timeout_s=120)
INP = SubAgentInput(agent_id="sa_t", role_name="generalist", purpose="find the cause")


def fixture_provider():
    return FixtureProvider.for_scenario(ROOT / "fixtures", "oom_killed")


async def test_hung_tool_ends_timeout_within_budget_with_stub_and_partial_history(db):
    llm = FakeLLM([tool_response("logs_query", {"service": "checkout-api", "query": "OOM", **WINDOW}),
                   tool_response("hung_tool", {})])
    env = await make_env(db, llm, roles=[role(max_seconds=2)],
                         providers=[fixture_provider(), HangingProvider(HANG_SPEC)])
    t0 = time.monotonic()
    ref = await run_subagent(env, INP, wave=1, incident_brief="b")
    assert time.monotonic() - t0 < 2 + 5
    assert ref.status == "timeout" and ref.strength == "inconclusive" and ref.citations == []
    # stub is stored and valid
    meta = doc_meta(await db.load_blob(ref.storage_uri))
    assert meta["status"] == "timeout" and meta["run_id"] == env.run_id
    # partial history saved: the completed call plus the in-flight hung call
    row = await db.fetchrow("SELECT status, tool_history, error_message FROM findings WHERE run_id=$1", env.run_id)
    hist = row["tool_history"]
    assert [h["tool"] for h in hist] == ["logs_query", "hung_tool"]
    assert hist[0]["status"] == "ok" and hist[1]["status"] == "interrupted_by_timeout"
    assert "wall-clock" in row["error_message"]
    ev = await env.journal.events(env.run_id, "subagent_end")
    assert ev[-1]["payload"]["timed_out"] is True


async def test_finished_exactly_at_the_deadline_keeps_the_real_finding(db, monkeypatch):
    """Barrier: the real finding commits, then the run hangs past the deadline. The timeout path must
    re-check the row and keep the finding, only attaching history (order: history, row check, stub-if-none)."""
    real_commit = subagent._commit_finding
    committed = []

    async def commit_then_deadline(*a, **k):
        ok = await real_commit(*a, **k)
        committed.append(ok)
        # The deadline fires at this very instant (after the real finding is durable, before the loop returns).
        # Raising here is the deterministic equivalent of the wait_for timeout landing on this await.
        raise asyncio.TimeoutError()
    monkeypatch.setattr(subagent, "_commit_finding", commit_then_deadline)

    llm = FakeLLM([tool_response("logs_query", {"service": "checkout-api", "query": "OOM", **WINDOW}),
                   tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm, roles=[role(max_seconds=60)])
    ref = await run_subagent(env, INP, wave=0, incident_brief="b")
    assert committed == [True]
    assert ref.status == "succeeded" and ref.strength == "strong" and ref.citations == ["log-002"]
    body = await db.load_blob(ref.storage_uri)
    assert doc_meta(body)["status"] == "succeeded"                      # real body, not a stub
    row = await db.fetchrow("SELECT status, tool_history FROM findings WHERE run_id=$1", env.run_id)
    assert row["status"] == "succeeded"
    assert [h["tool"] for h in row["tool_history"]] == ["logs_query", TERMINAL_TOOL]   # history was added
    ev = await env.journal.events(env.run_id, "subagent_end")
    assert ev[-1]["payload"]["timed_out"] is True and ev[-1]["payload"]["status"] == "succeeded"


async def test_timeout_never_overwrites_a_terminal_row_even_if_checked_late(db):
    """Compare-and-set: a stub write against an already-final row is a no-op."""
    env = await make_env(db, FakeLLM([]), roles=[role()])
    st = subagent._State(env=env, role=role(), agent_id="x", purpose="p", wave=0, brief="")
    await subagent._open_row(st)
    assert await subagent._write_stub(st, "failed", "first")
    assert not await subagent._write_stub(st, "timeout", "second")
    assert await db.fetchval("SELECT status FROM findings") == "failed"


async def test_model_that_never_finishes_yields_stub_not_crash(db):
    # keeps calling a (working) tool forever; the turn budget ends it with an inconclusive stub
    llm = FakeLLM(responder=lambda r: tool_response("logs_query", {"service": "checkout-api", "query": "x", **WINDOW}))
    env = await make_env(db, llm, roles=[role(max_turns=5)])
    ref = await run_subagent(env, INP, wave=0, incident_brief="b")
    assert ref.status == "inconclusive" and ref.storage_uri
    assert doc_meta(await db.load_blob(ref.storage_uri))["self_assessed_strength"] == "inconclusive"

    # a model that only ever answers in prose
    env2 = await make_env(db, FakeLLM(responder=lambda r: text_response("done!")), roles=[role()])
    ref2 = await run_subagent(env2, INP, wave=0, incident_brief="b")
    assert ref2.status == "failed" and ref2.storage_uri


async def test_slow_model_call_is_cut_by_the_wall_clock(db):
    class SlowLLM(FakeLLM):
        async def complete(self, **kw):
            await asyncio.sleep(60)

    env = await make_env(db, SlowLLM(), roles=[role(max_seconds=1)])
    t0 = time.monotonic()
    ref = await run_subagent(env, INP, wave=0, incident_brief="b")
    assert time.monotonic() - t0 < 6 and ref.status == "timeout"


async def test_cancellation_marks_row_cancelled_and_propagates(db):
    env = await make_env(db, FakeLLM([tool_response("hung_tool", {})]), roles=[role(max_seconds=30)],
                         providers=[fixture_provider(), HangingProvider(HANG_SPEC)])
    task = asyncio.create_task(run_subagent(env, INP, wave=0, incident_brief="b"))
    for _ in range(100):                                  # wait until the hung call is in flight
        await asyncio.sleep(0.05)
        if await db.fetchval("SELECT count(*) FROM findings") and env.gateway.calls:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await db.fetchval("SELECT status FROM findings") == "cancelled"

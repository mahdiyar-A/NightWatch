"""P7 gateway: cache, cap/summarise, mutation guard, cache failure, recording, command safety."""
from __future__ import annotations

import asyncio
import json
import random
import string

import pytest

from nightwatch import metrics
from nightwatch.config import Settings
from nightwatch.gateway import Gateway
from nightwatch.llm import FakeLLM, text_response, tool_response
from nightwatch.providers.base import CallContext, ProviderRegistry, ToolResult, ToolSpec


def _aws_key(seed: int = 7) -> str:
    rnd = random.Random(seed)
    return "AKIA" + "".join(rnd.choice(string.ascii_uppercase + "234567") for _ in range(16))


AWS = _aws_key()


def _schema(**props):
    return {"type": "object", "properties": props}


class FakeProvider:
    name = "fake"

    def __init__(self, big_size: int = 1_000_000):
        self.tools = [
            ToolSpec("read_logs", "read logs", _schema(q={"type": "string"}), "logs"),
            ToolSpec("big_dump", "huge output", _schema(n={"type": "integer"}), "logs"),
            ToolSpec("slow", "hangs", _schema(), "metrics", timeout_s=0.2),
            ToolSpec("boom", "raises", _schema(), "metrics"),
            ToolSpec("restart", "mutating", _schema(service={"type": "string"}), "remediation",
                     mutates=True, cacheable=False, idempotent=False),
            ToolSpec("shell", "run a read-only command", _schema(command={"type": "string"}), "runtime_state",
                     cacheable=False),
        ]
        self.calls: list[tuple[str, dict]] = []
        line = f"2026-12-01T00:00:00Z ERROR conn refused key={AWS} id=log-1\n"
        self.big = (line * (big_size // len(line) + 1))[:big_size]

    async def call(self, tool, args, ctx):
        self.calls.append((tool, dict(args)))
        if tool == "read_logs":
            return ToolResult(json.dumps({"count": 1, "results": [{"id": "log-1", "msg": f"auth with {AWS}"}]}))
        if tool == "big_dump":
            return ToolResult(self.big)
        if tool == "slow":
            await asyncio.sleep(10)
        if tool == "boom":
            raise RuntimeError(f"exploded with {AWS}")
        if tool == "restart":
            return ToolResult(json.dumps({"success": True}))
        if tool == "shell":
            return ToolResult(f"ran: {args['command']}")
        return ToolResult("?")


def _llm():
    def responder(req):
        if req.purpose == "judge":
            return tool_response("verdict", {"decision": "allow", "reason": "read-only"})
        if req.purpose == "summarize":
            return text_response("SUMMARY: repeated connection refused errors (log-1)")
        raise AssertionError(f"unexpected purpose {req.purpose}")
    return FakeLLM(responder=responder)


def _ctx(db, journal, run_id=1, **kw):
    return CallContext(run_id=run_id, incident_id=1, agent_id="sa_1", role="signal_analyst", db=db,
                       journal=journal, **kw)


@pytest.fixture
def setup(db, journal):
    prov = FakeProvider()
    llm = _llm()
    gw = Gateway(ProviderRegistry([prov]), llm, db, Settings())
    return gw, prov, llm


async def test_specs_exclude_mutating(setup):
    gw, _, _ = setup
    names = {s.name for s in gw.specs_for(["logs", "remediation", "runtime_state"])}
    assert "restart" not in names and {"read_logs", "shell"} <= names
    assert "remediation" not in gw.available_capabilities()


async def test_second_identical_call_is_cache_hit(setup, db, journal):
    gw, prov, _ = setup
    r1 = await gw.call(_ctx(db, journal), "read_logs", {"q": "x"})
    r2 = await gw.call(_ctx(db, journal), "read_logs", {"q": "x"})
    assert not r1.cached and r2.cached and r1.content == r2.content
    assert [c for c in prov.calls if c[0] == "read_logs"] == [("read_logs", {"q": "x"})]
    assert metrics.get("tool_cache_hits", tool="read_logs") == 1
    rows = await db.fetch("SELECT cached FROM tool_calls WHERE tool='read_logs' ORDER BY id")
    assert [r["cached"] for r in rows] == [False, True]
    # run-scoped: another run misses
    r3 = await gw.call(_ctx(db, journal, run_id=2), "read_logs", {"q": "x"})
    assert not r3.cached and len(prov.calls) == 2


async def test_output_is_redacted_everywhere(setup, db, journal):
    gw, _, _ = setup
    r = await gw.call(_ctx(db, journal), "read_logs", {"q": AWS})
    assert AWS not in r.content and "[REDACTED:aws-access-token]" in r.content
    dump = json.dumps([dict(x) for x in await db.fetch("SELECT * FROM tool_calls")], default=str)
    dump += json.dumps([dict(x) for x in await db.fetch("SELECT * FROM tool_cache")], default=str)
    dump += json.dumps([dict(x) for x in await db.fetch("SELECT * FROM run_events")], default=str)
    assert AWS not in dump


async def test_mutating_tool_refused_for_investigators(setup, db, journal):
    gw, prov, _ = setup
    r = await gw.call(_ctx(db, journal), "restart", {"service": "api"})
    assert r.refused and r.meta["layer"] == "mutation_guard"
    assert not [c for c in prov.calls if c[0] == "restart"]
    ev = await journal.events(1, "safety_block")
    assert ev and ev[0]["payload"]["layer"] == "mutation_guard"
    # the effect executor may call it, and it is never cached
    for _ in range(2):
        ok = await gw.call(_ctx(db, journal, allow_mutating=True), "restart", {"service": "api"})
        assert not ok.refused and not ok.cached
    assert len([c for c in prov.calls if c[0] == "restart"]) == 2


class BrokenCache:
    async def get(self, *a):
        raise ConnectionError("cache down")

    async def put(self, *a):
        raise ConnectionError("cache down")


async def test_cache_backend_failure_still_calls(db, journal):
    prov = FakeProvider()
    gw = Gateway(ProviderRegistry([prov]), _llm(), db, Settings(), cache=BrokenCache())
    for _ in range(2):
        r = await gw.call(_ctx(db, journal), "read_logs", {"q": "x"})
        assert not r.is_error and "log-1" in r.content
    assert len(prov.calls) == 2
    assert metrics.get("tool_cache_errors", op="get") == 2


async def test_large_output_capped_and_summarizer_sees_no_secret(setup, db, journal):
    gw, _, llm = setup
    s = Settings()
    r = await gw.call(_ctx(db, journal), "big_dump", {"n": 1})
    assert "SUMMARY" in r.content and len(r.content) <= s.output_pass_through + 200
    summ = [c for c in llm.calls if c.purpose == "summarize"]
    assert len(summ) == 1
    model_input = summ[0].messages[0].content
    assert AWS not in model_input and "[REDACTED:aws-access-token]" in model_input
    assert len(model_input) <= s.output_max_summary_input + 1000
    # same output under different args: memoised, summariser not called again
    await gw.call(_ctx(db, journal), "big_dump", {"n": 2})
    assert len([c for c in llm.calls if c.purpose == "summarize"]) == 1


async def test_summarizer_failure_truncates(db, journal):
    prov = FakeProvider(big_size=100_000)
    gw = Gateway(ProviderRegistry([prov]), FakeLLM([RuntimeError("model down")]), db, Settings())
    r = await gw.call(_ctx(db, journal), "big_dump", {"n": 1})
    assert "truncated" in r.content and len(r.content) < Settings().output_pass_through + 200
    assert AWS not in r.content


async def test_timeout_and_exception_become_error_results(setup, db, journal):
    gw, _, _ = setup
    r = await gw.call(_ctx(db, journal), "slow", {})
    assert r.is_error and "timed out" in r.content
    r = await gw.call(_ctx(db, journal), "boom", {})
    assert r.is_error and "RuntimeError" in r.content and AWS not in r.content
    rows = await db.fetch("SELECT is_error FROM tool_calls WHERE tool IN ('slow','boom')")
    assert all(x["is_error"] for x in rows) and len(rows) == 2


async def test_unknown_tool(setup, db, journal):
    gw, _, _ = setup
    r = await gw.call(_ctx(db, journal), "nope", {})
    assert r.is_error and "unknown tool" in r.content


async def test_command_tool_goes_through_safety(setup, db, journal):
    gw, prov, llm = setup
    ok = await gw.call(_ctx(db, journal), "shell", {"command": "kubectl get pods -n prod"})
    assert not ok.is_error and ok.content.startswith("ran:")
    assert any(c.purpose == "judge" for c in llm.calls)
    bad = await gw.call(_ctx(db, journal), "shell", {"command": "kubectl get pods && rm -rf /"})
    assert bad.refused and bad.meta["layer"] == "signature"
    assert [c[1]["command"] for c in prov.calls if c[0] == "shell"] == ["kubectl get pods -n prod"]
    ev = await journal.events(1, "safety_block")
    assert ev[-1]["payload"]["rule_id"] == bad.meta["rule_id"]
    assert metrics.get("safety_blocks", layer="signature") == 1


async def test_progress_reported_and_bounded(db, journal):
    class Rec:
        def __init__(self):
            self.ticks, self.bounds = 0, []

        def progress(self):
            self.ticks += 1

        def bounded(self, seconds, label):
            from contextlib import contextmanager

            @contextmanager
            def cm():
                self.bounds.append((seconds, label))
                yield
            return cm()

    rec = Rec()
    gw = Gateway(ProviderRegistry([FakeProvider()]), _llm(), db, Settings())
    await gw.call(_ctx(db, journal, progress=rec), "read_logs", {"q": "y"})
    assert rec.ticks >= 2 and rec.bounds == [(30.0, "tool read_logs")]

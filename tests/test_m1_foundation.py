"""M1: schema, config clamping, journal, fake model, fixture provider."""
import asyncio
import json

import asyncpg
import pytest

from nightwatch.config import Settings, env_int
from nightwatch.llm import FakeLLM, LLMError, Message, tool_response
from nightwatch.models import TriageDecision
from nightwatch.providers import CallContext, FixtureProvider, ProviderRegistry
from nightwatch.providers.simple_gateway import SimpleGateway
from nightwatch.util import split_frontmatter


def test_env_clamps_and_falls_back(monkeypatch):
    monkeypatch.setenv("X_LIM", "9999999")
    assert env_int("X_LIM", 5, 1, 100) == 100
    monkeypatch.setenv("X_LIM", "banana")
    assert env_int("X_LIM", 5, 1, 100) == 5
    monkeypatch.setenv("X_LIM", "-3")
    assert env_int("X_LIM", 5, 1, 100) == 1
    monkeypatch.delenv("X_LIM")
    assert env_int("X_LIM", 5, 1, 100) == 5


def test_settings_defaults_match_spec():
    s = Settings()
    assert (s.max_per_window, s.max_per_hour, s.max_concurrent) == (5, 30, 6)
    assert s.run_timeout_s == 3600 and s.heartbeat_s == 30 and s.stall_idle_s == 300


def test_frontmatter_split_is_linear_and_strict():
    assert split_frontmatter("---\na: 1\n---\nbody") == ("a: 1", "body")
    assert split_frontmatter("no fence") is None
    assert split_frontmatter("---\nnever closed") is None
    assert split_frontmatter("---\n" + "-" * 200000) is None  # no pathological backtracking


async def test_journal_is_append_only(db, journal):
    eid = await journal.append(1, "hello", {"a": 1})
    assert eid
    assert [e["kind"] for e in await journal.events(1)] == ["hello"]
    with pytest.raises(asyncpg.PostgresError):
        await db.execute("UPDATE run_events SET kind='x'")
    with pytest.raises(asyncpg.PostgresError):
        await db.execute("DELETE FROM run_events")


async def test_fake_llm_script_and_structured():
    llm = FakeLLM([tool_response("t", {"x": 1}), TriageDecision(mode="single", rationale="r"), LLMError("boom")])
    r = await llm.complete(system="s", messages=[Message("user", "hi")])
    assert r.tool_calls[0].name == "t"
    d = await llm.structured(system="s", messages=[], schema=TriageDecision)
    assert d.rationale == "r"
    with pytest.raises(LLMError):
        await llm.complete(system="s", messages=[])
    assert len(llm.calls) == 3


async def test_fixture_provider_requires_window_and_filters(fixtures_dir):
    p = FixtureProvider.for_scenario(fixtures_dir, "oom_killed")
    ctx = CallContext(run_id=1, incident_id=1, agent_id="a", role="generalist")
    bad = await p.call("logs_query", {"service": "checkout-api"}, ctx)
    assert bad.is_error and "time window" in bad.content
    ok = await p.call("logs_query", {"service": "checkout-api", "level": "error",
                                      "start": "2026-03-02T14:00:00Z", "end": "2026-03-02T14:10:00Z"}, ctx)
    data = json.loads(ok.content)
    assert data["count"] == 1 and data["results"][0]["id"] == "log-002"
    empty = json.loads((await p.call("logs_query", {"service": "nope", "start": "2026-03-02T14:00:00Z",
                                                    "end": "2026-03-02T14:10:00Z"}, ctx)).content)
    assert empty["count"] == 0


async def test_gateway_refuses_mutating_tools(db, fixtures_dir):
    reg = ProviderRegistry([FixtureProvider.for_scenario(fixtures_dir, "oom_killed")])
    gw = SimpleGateway(reg)
    assert "restart_service" not in {s.name for s in gw.specs_for(["remediation", "logs"])}
    ctx = CallContext(run_id=1, incident_id=1, agent_id="a", role="generalist", db=db)
    res = await gw.call(ctx, "restart_service", {"service": "checkout-api"})
    assert res.refused and res.is_error

"""Capability-aware routing: cheapest sufficient model, escalation, strictness, probe, breaker."""
import pytest
from pydantic import BaseModel

from nightwatch.llm import FakeLLM, LLMError, Message, ToolDef, text_response, tool_response
from nightwatch.llm.router import ModelRouter, Profile, Tier

TOOLS = [ToolDef("t", "d", {"type": "object"})]


class Plan(BaseModel):
    mode: str


def profiles(small=None, mid=None, big=None):
    return [Profile("small", small or FakeLLM(responder=lambda r: text_response("s")), "s-id", Tier.LIGHT, 0.1),
            Profile("mid", mid or FakeLLM(responder=lambda r: tool_response("t", {})), "m-id", Tier.STANDARD, 1.0),
            Profile("big", big or FakeLLM(responder=lambda r: tool_response("t", {})), "b-id", Tier.HEAVY, 3.0)]


async def ask(router, purpose, **kw):
    return await router.complete(system="s", messages=[Message("user", "x")], purpose=purpose, **kw)


async def test_cheapest_sufficient_model_is_chosen_per_purpose():
    ps = profiles()
    r = ModelRouter(ps)
    await ask(r, "summarize")
    await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    await ask(r, "synthesis", tools=TOOLS, tool_choice="any")
    assert [(p.name, p.calls) for p in ps] == [("small", 1), ("mid", 1), ("big", 1)]


async def test_role_can_lower_the_bar_with_tier_alias():
    ps = profiles(small=FakeLLM(responder=lambda r: tool_response("t", {})))
    ps[0].tier = Tier.LIGHT
    r = ModelRouter(ps)
    await ask(r, "investigator", tools=TOOLS, tool_choice="any", model="tier:light")
    assert ps[0].calls == 1                                  # an easy lookup role ran on the small model


async def test_failure_escalates_upward_and_never_downward():
    ps = profiles(mid=FakeLLM(responder=lambda r: (_ for _ in ()).throw(LLMError("boom"))))
    r = ModelRouter(ps)
    out = await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert out.tool_calls and ps[2].calls == 1 and ps[0].calls == 0
    assert r.escalations[0]["model"] == "mid" and r.escalations[0]["escalated"]


async def test_prose_instead_of_forced_tool_call_counts_as_capability_failure():
    ps = profiles(mid=FakeLLM(responder=lambda r: text_response("I would just say it is DNS")))
    r = ModelRouter(ps)
    out = await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert out.tool_calls and ps[2].calls == 1


async def test_strict_purpose_refuses_to_degrade():
    r = ModelRouter(profiles()[:1])                          # only a light model exists
    with pytest.raises(LLMError, match="no capable model"):
        await ask(r, "synthesis", tools=TOOLS, tool_choice="any")
    assert (await ask(r, "summarize")).text == "s"           # relaxed purposes may use whatever exists


async def test_structured_escalates_on_validation_failure():
    bad = FakeLLM(responder=lambda r: {"wrong": 1})
    good = FakeLLM(responder=lambda r: Plan(mode="single"))
    r = ModelRouter(profiles(mid=bad, big=good))
    assert (await r.structured(system="s", messages=[], schema=Plan, purpose="triage")).mode == "single"


async def test_probe_caps_models_that_cannot_call_tools():
    ps = profiles(mid=FakeLLM(responder=lambda r: text_response("no tools here")),
                  big=FakeLLM(responder=lambda r: tool_response("echo", {"value": 7})))
    r = ModelRouter(ps)
    report = await r.probe()
    assert {x["model"]: x["tools_ok"] for x in report} == {"small": False, "mid": False, "big": True}
    assert ps[1].tier == Tier.LIGHT and not ps[1].supports_tools
    await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert ps[2].calls >= 1                                   # only the probed-good model gets tool work


async def test_circuit_breaker_stops_sending_traffic_to_a_failing_model():
    now = [0.0]
    ps = profiles(mid=FakeLLM(responder=lambda r: (_ for _ in ()).throw(LLMError("down"))))
    r = ModelRouter(ps, clock=lambda: now[0])
    for _ in range(3):
        await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert not ps[1].healthy(now[0])
    before = len(ps[1].llm.calls)
    await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert len(ps[1].llm.calls) == before                     # skipped while the breaker is open
    now[0] += 61
    assert ps[1].healthy(now[0])


async def test_probe_rate_limit_keeps_declared_tier():
    limited = FakeLLM(responder=lambda r: (_ for _ in ()).throw(LLMError("429 slow down", retryable=True)))
    ps = profiles(mid=limited)
    r = ModelRouter(ps)
    await r.probe()
    assert ps[1].tier == Tier.STANDARD and ps[1].supports_tools           # a rate limit is not a capability verdict
    assert not ps[1].healthy(r.clock())                                    # but it is rested briefly


async def test_pacer_spaces_requests_and_caps_concurrency():
    import asyncio
    import time
    ps = profiles()
    ps[1].rpm = 600.0              # 0.1 s between starts
    ps[1].max_concurrent = 1
    r = ModelRouter(ps)
    t0 = time.monotonic()
    await asyncio.gather(*[ask(r, "investigator", tools=TOOLS, tool_choice="any") for _ in range(4)])
    assert time.monotonic() - t0 >= 0.3                       # four calls cannot start closer than 0.1 s apart
    assert ps[1].calls == 4


async def test_exhausted_daily_quota_benches_the_model_until_it_returns():
    now = [0.0]
    ps = profiles(mid=FakeLLM(responder=lambda r: (_ for _ in ()).throw(LLMError("quota", retryable=True, retry_after=21900.0))))
    r = ModelRouter(ps, clock=lambda: now[0])
    out = await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert out.tool_calls and ps[2].calls == 1                      # escalated for this call
    assert not ps[1].healthy(now[0]) and not ps[1].healthy(now[0] + 21000)
    now[0] += 21901
    assert ps[1].healthy(now[0])


async def test_wait_for_quota_budget_waits_for_the_first_model_to_return(monkeypatch):
    import time
    monkeypatch.setenv("LLM_WAIT_FOR_QUOTA_S", "5")
    ps = profiles()
    r = ModelRouter(ps)
    for p in ps[1:]:
        p.unhealthy_until = time.monotonic() + 0.3                    # every capable model is resting briefly
    t0 = time.monotonic()
    out = await ask(r, "investigator", tools=TOOLS, tool_choice="any")
    assert out.tool_calls and time.monotonic() - t0 >= 0.25            # it waited, then used the recovered model


async def test_default_is_to_fail_fast_when_everything_capable_is_resting(monkeypatch):
    import time
    monkeypatch.delenv("LLM_WAIT_FOR_QUOTA_S", raising=False)
    ps = profiles()
    r = ModelRouter(ps)
    for p in ps[1:]:
        p.unhealthy_until = time.monotonic() + 600
    with pytest.raises(LLMError, match="no capable model"):
        await ask(r, "investigator", tools=TOOLS, tool_choice="any")

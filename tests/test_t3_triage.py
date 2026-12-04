"""T3: triage always yields a valid, bounded wave (property tests + journaling)."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

from hypothesis import HealthCheck, given, settings as hsettings, strategies as st

from nightwatch.agents.contracts import AgentEnv, Role
from nightwatch.config import Settings
from nightwatch.llm import FakeLLM, LLMError
from nightwatch.models import InvestigatorTask, TriageDecision
from nightwatch.triage import filter_plan, triage_incident

ROLE_NAMES = ["signal_analyst", "change_analyst", "state_inspector", "runbook_reader", "history_reader", "generalist"]
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
S = Settings()


def mkrole(name, tools=("logs",)):
    return Role(name, f"{name} role", tuple(tools), 10, 60, 5, "body")


class FakeRegistry:
    def __init__(self, roles=None, broken=False):
        self.roles = {r.name: r for r in (roles if roles is not None else [mkrole(n) for n in ROLE_NAMES])}
        self.broken = broken
        self.offered_caps = None

    def get(self, name):
        return self.roles.get(name)

    def names(self):
        if self.broken:
            raise RuntimeError("registry down")
        return set(self.roles)

    def list_available_roles(self, caps):
        if self.broken:
            raise RuntimeError("registry down")
        self.offered_caps = set(caps)
        return [r for r in self.roles.values() if set(r.tools) <= set(caps)]


class MemJournal:
    def __init__(self):
        self.events = []

    async def append(self, run_id, kind, payload=None):
        self.events.append((kind, payload or {}))
        return len(self.events)


def make_env(llm, registry=None, settings=S, caps=("logs",)):
    gw = SimpleNamespace(available_capabilities=lambda: set(caps))
    return AgentEnv(db=None, journal=MemJournal(), llm=llm, gateway=gw, roles=registry or FakeRegistry(),
                    settings=settings, run_id=1, incident_id=1)


def run(coro):
    """Hypothesis tests are sync; use a private loop so the session loop is untouched."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def assert_valid(dec: TriageDecision, settings=S, allowed=frozenset(ROLE_NAMES)):
    assert 1 <= len(dec.inputs) <= settings.max_subagents_per_wave
    ids = [i.agent_id for i in dec.inputs]
    assert len(set(ids)) == len(ids) and all(ID_RE.match(x) for x in ids)
    assert all(i.role_name in allowed for i in dec.inputs)
    assert sum(i.role_name == "generalist" for i in dec.inputs) <= settings.generalist_cap
    assert dec.mode == ("single" if len(dec.inputs) == 1 else "fanout")


role_st = st.one_of(st.sampled_from(ROLE_NAMES), st.text(max_size=20), st.none())
id_st = st.one_of(st.none(), st.sampled_from(["a", "b", "sa_dup_1", "sa_dup_2", "x/y", ""]), st.text(max_size=100))
input_st = st.builds(InvestigatorTask, agent_id=id_st, role_name=role_st, purpose=st.text(max_size=50))
plan_st = st.lists(input_st, max_size=40)
sev_st = st.sampled_from([None, "critical", "high", "medium", "low", "info", "LOW", "weird"])
svc_st = st.lists(st.sampled_from(["api", "db", "cache", " "]), max_size=4)


@hsettings(max_examples=300, deadline=None)
@given(plan=plan_st, sev=sev_st, svcs=svc_st, reserved=st.lists(st.sampled_from(["a", "b", "sa_dup_1"]), max_size=3),
       cap=st.one_of(st.none(), st.integers(1, 12)))
def test_filter_plan_always_valid_and_bounded(plan, sev, svcs, reserved, cap):
    out = filter_plan(plan, allowed_roles=set(ROLE_NAMES), severity=sev, services=svcs, settings=S,
                      reserved_ids=reserved, max_inputs=cap)
    assert_valid(out.decision())
    assert len(out.inputs) <= (cap or S.max_subagents_per_wave)
    assert not ({i.agent_id for i in out.inputs} & set(reserved))
    if (sev or "").lower() in ("low", "info") and len({s.strip() for s in svcs if s.strip()}) <= 1:
        assert len(out.inputs) == 1
    assert [s.name for s in out.steps][0] == "drop_unknown_roles"


@hsettings(max_examples=100, deadline=None)
@given(plan=plan_st)
def test_registry_unreadable_gives_general_alone(plan):
    out = filter_plan(plan, allowed_roles=None, severity="high", services=["a", "b"], settings=S)
    assert [i.role_name for i in out.inputs] == ["generalist"]


@hsettings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(plan=st.lists(input_st, max_size=25), sev=sev_st)
def test_triage_incident_valid_for_any_model_plan(plan, sev):
    llm = FakeLLM([TriageDecision(mode="fanout", inputs=plan, rationale="r")])
    dec = run(triage_incident(make_env(llm), "api 500s", sev, ["api", "db"]))
    assert_valid(dec)


def test_hallucinated_roles_dropped_and_journaled():
    plan = [InvestigatorTask(agent_id="a", role_name="signal_analyst", purpose="p"),
            InvestigatorTask(agent_id="b", role_name="telepathy", purpose="p"),
            InvestigatorTask(agent_id="c", role_name="change_analyst", purpose="p")]
    env = make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)]))
    dec = run(triage_incident(env, "x", "high", ["api"]))
    assert [i.role_name for i in dec.inputs] == ["signal_analyst", "change_analyst"]
    steps = {p["step"]: p for k, p in env.journal.events if k == "triage.filter"}
    assert set(steps) == {"drop_unknown_roles", "rename_duplicate_ids", "role_caps", "wave_cap",
                          "severity_single", "empty_plan_generalist"}
    assert steps["drop_unknown_roles"]["dropped"][0]["role_name"] == "telepathy"


def test_duplicate_ids_renamed_collision_free():
    plan = [InvestigatorTask(agent_id="x", role_name="signal_analyst"), InvestigatorTask(agent_id="x", role_name="change_analyst"),
            InvestigatorTask(agent_id="sa_dup_1", role_name="state_inspector"), InvestigatorTask(agent_id=None, role_name="runbook_reader")]
    out = filter_plan(plan, allowed_roles=set(ROLE_NAMES), severity="high", services=[], settings=S)
    ids = [i.agent_id for i in out.inputs]
    assert ids[0] == "x" and ids[2] == "sa_dup_1" and len(set(ids)) == 4


def test_twenty_generalist_capped_in_order():
    plan = [InvestigatorTask(agent_id=f"g{i}", role_name="generalist") for i in range(20)]
    dec = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)])), "x", "high", ["a"]))
    assert [i.agent_id for i in dec.inputs] == ["g0", "g1", "g2"]


def test_wave_cap_applies_to_mixed_roles():
    plan = [InvestigatorTask(agent_id=f"a{i}", role_name=ROLE_NAMES[i % 5]) for i in range(20)]
    s = Settings(max_subagents_per_wave=4)
    dec = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)]), settings=s), "x", "high", ["a"]))
    assert len(dec.inputs) == 4


def test_low_severity_single_unless_several_services():
    plan = [InvestigatorTask(agent_id="a", role_name="signal_analyst"), InvestigatorTask(agent_id="b", role_name="change_analyst")]
    one = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)])), "x", "low", ["api"]))
    assert one.mode == "single" and [i.agent_id for i in one.inputs] == ["a"]
    many = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)])), "x", "info", ["api", "db"]))
    assert len(many.inputs) == 2


def test_empty_plan_gives_general():
    dec = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="fanout", inputs=[])])), "x", "high", ["a"]))
    assert [i.role_name for i in dec.inputs] == ["generalist"] and dec.mode == "single"


def test_mostly_hallucinated_plan_falls_back_to_general():
    plan = [InvestigatorTask(agent_id="a", role_name="signal_analyst"), InvestigatorTask(agent_id="b", role_name="nope")]
    env = make_env(FakeLLM([TriageDecision(mode="fanout", inputs=plan)]))
    dec = run(triage_incident(env, "x", "high", ["a", "b"]))
    assert [i.role_name for i in dec.inputs] == ["generalist"]
    assert any(k == "triage.fallback" and p["reason"] == "one_usable_role" for k, p in env.journal.events)


def test_single_valid_role_plan_is_kept():
    dec = run(triage_incident(make_env(FakeLLM([TriageDecision(mode="single", inputs=[
        InvestigatorTask(agent_id="a", role_name="state_inspector")])])), "x", "high", ["a"]))
    assert [i.role_name for i in dec.inputs] == ["state_inspector"]


def test_malformed_output_and_llm_exception_fall_back():
    for script in ([{"mode": "fanout", "inputs": "not a list"}], [LLMError("boom")], [RuntimeError("weird")], [],
                   [TypeError("x")]):
        env = make_env(FakeLLM(script))
        dec = run(triage_incident(env, "x", "high", ["a"]))
        assert [i.role_name for i in dec.inputs] == ["generalist"]
        assert_valid(dec)
        assert any(k == "triage.error" for k, _ in env.journal.events)


def test_registry_unreadable_triage_is_general_alone_without_llm_call():
    llm = FakeLLM([TriageDecision(inputs=[InvestigatorTask(agent_id="a", role_name="signal_analyst")])])
    dec = run(triage_incident(make_env(llm, FakeRegistry(broken=True)), "x", "high", ["a"]))
    assert [i.role_name for i in dec.inputs] == ["generalist"] and not llm.calls


def test_only_roles_with_available_tools_are_offered():
    reg = FakeRegistry([mkrole("signal_analyst", ["logs"]), mkrole("state_inspector", ["runtime_state"]), mkrole("generalist", ["logs"])])
    llm = FakeLLM([TriageDecision(mode="fanout", inputs=[
        InvestigatorTask(agent_id="a", role_name="state_inspector"), InvestigatorTask(agent_id="b", role_name="signal_analyst")])])
    dec = run(triage_incident(make_env(llm, reg, caps=("logs",)), "x", "high", ["a"]))
    prompt = llm.calls[0].messages[0].content
    assert "signal_analyst" in prompt and "state_inspector" not in prompt
    # a role without tools is also refused if the model asks for it anyway
    assert "state_inspector" not in [i.role_name for i in dec.inputs]


def test_triage_hung_model_times_out_to_general(monkeypatch):
    import nightwatch.triage.triage as t
    monkeypatch.setattr(t, "TRIAGE_TIMEOUT_S", 0.05)

    class Hung:
        async def structured(self, **kw):
            await asyncio.sleep(5)

    env = make_env(Hung())
    dec = run(triage_incident(env, "x", "high", ["a"]))
    assert [i.role_name for i in dec.inputs] == ["generalist"]
    assert any(k == "triage.error" and "TimeoutError" in p["reason"] for k, p in env.journal.events)

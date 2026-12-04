"""Analyzer/LLM agreement is computed in code and feeds the report's confidence."""
from __future__ import annotations

from types import SimpleNamespace

from nightwatch.agents.contracts import AgentEnv, FindingRef, Role
from nightwatch.analyzers import Signal
from nightwatch.config import Settings
from nightwatch.dispatch import run_investigation
from nightwatch.llm import FakeLLM
from nightwatch.models import InvestigatorTask, TriageDecision
from nightwatch.providers import FixtureProvider, ProviderRegistry
from nightwatch.providers.base import CallContext
from nightwatch.providers.simple_gateway import SimpleGateway
from nightwatch.synthesis import HypothesisDraft, StoredFinding, SynthesisOutput, build_report, compute_confidence
from nightwatch.synthesis.report import SignalView
from nightwatch.synthesis.synthesize import build_prompt

OOM = Signal("oom_killed", ("k8s-001", "log-002"), "2026-03-02T14:03:41+00:00", "checkout-api",
             "1 container(s) last terminated with reason OOMKilled", "strong")
TIMEOUTS = Signal("dependency_timeout", ("log-9",), None, "api", "3 log line(s) report calls timing out", "moderate")


def finding(agent: str, strength: str | None = "strong", status: str = "succeeded", cites=("deploy-001",)):
    return StoredFinding(agent, "signal_analyst", 0, status, strength, "p", list(cites))


def decision(*statements: tuple[str, list[str], list[str]]) -> SynthesisOutput:
    return SynthesisOutput(summary="s", hypotheses=[HypothesisDraft(statement=s, supporting_agents=a, citations=c)
                                                    for s, a, c in statements])


FIND = [finding("sa_a")]
DEPLOY = ("Deploy a1b2c3d regressed checkout", ["sa_a"], ["deploy-001"])


def test_no_signals_is_byte_identical_to_strength_only_rule():
    for fs, top, unf in [(FIND, "strong", False), (FIND + [finding("sa_b", None, "timeout", ())], "strong", False),
                         (FIND, "moderate", True), ([], None, False)]:
        assert compute_confidence(fs, top, unfinished=unf) == compute_confidence(fs, top, unfinished=unf, signals=())
    rep = build_report(FIND, decision(DEPLOY))
    assert rep.signals == [] and rep.verification is None and "Code-detected" not in rep.to_markdown()
    assert (rep.confidence, rep.confidence_reasons) == ("strong", ["best supporting finding is strong"])


def test_unaddressed_strong_signal_caps_at_moderate():
    rep = build_report(FIND, decision(DEPLOY), signals=[OOM])
    assert rep.confidence == "moderate" and rep.signals[0].status == "unaddressed"
    assert any("code detected 'oom_killed' (k8s-001, log-002) that no hypothesis addresses" in r
               for r in rep.confidence_reasons)
    md = rep.to_markdown()
    assert "## Code-detected signals" in md and "**oom_killed** (strong, unaddressed)" in md


def test_moderate_signal_is_a_hint_not_a_cap():
    rep = build_report(FIND, decision(DEPLOY), signals=[TIMEOUTS])
    assert rep.confidence == "strong" and rep.signals[0].status == "unaddressed"


def test_signal_addressed_only_by_a_lower_hypothesis_does_not_cap():
    rep = build_report(FIND + [finding("sa_b", "moderate", cites=("k8s-001",))],
                       decision(DEPLOY, ("Container hits its memory limit", ["sa_b"], ["k8s-001"])), signals=[OOM])
    assert rep.signals[0].status == "addressed" and rep.confidence == "strong"


def test_corroboration_by_citation_or_keyword():
    by_cite = build_report([finding("sa_a", cites=("k8s-001",))], decision(("Pods restart", ["sa_a"], ["k8s-001"])),
                           signals=[OOM])
    by_word = build_report(FIND, decision(("Cart cache v2 pushes the pod past its memory limit", ["sa_a"], [])),
                           signals=[OOM])
    for rep in (by_cite, by_word):
        assert rep.signals[0].status == "corroborated" and rep.confidence == "strong"
        assert "corroborated by analyzer oom_killed" in rep.confidence_reasons


def test_corroborated_signal_keeps_strong_despite_an_incomplete_branch():
    fs = [finding("sa_a", cites=("k8s-001",)), finding("sa_b", None, "timeout", ())]
    hyp = decision(("OOM kill under the new memory limit", ["sa_a"], ["k8s-001"]))
    assert build_report(fs, hyp).confidence == "moderate"                     # the existing blanket cap
    rep = build_report(fs, hyp, signals=[OOM])
    assert rep.confidence == "strong"
    assert any(r.startswith("kept strong despite 1 incomplete branch(es)") for r in rep.confidence_reasons)
    assert build_report(fs, hyp, signals=[OOM], unfinished_reason="error").confidence == "moderate"


def test_shadow_mode_shows_signals_but_does_not_change_confidence():
    rep = build_report(FIND, decision(DEPLOY), signals=[OOM], analyzer_mode="shadow")
    assert rep.confidence == "strong" and rep.signals[0].status == "unaddressed"
    assert "shadow: analyzers/verification would set confidence to moderate" in rep.confidence_reasons


def test_signal_views_round_trip_in_report_json():
    data = build_report(FIND, decision(DEPLOY), signals=[OOM]).to_dict()
    assert SignalView(**data["signals"][0]).evidence_ids == ["k8s-001", "log-002"]


def test_synthesis_prompt_carries_signals_as_hints():
    env = SimpleNamespace(settings=Settings(), roles=None, gateway=None)
    plain, _, _ = build_prompt(env, "brief", FIND, 0)
    hinted, _, _ = build_prompt(env, "brief", FIND, 0, [OOM])
    assert "Code-detected signals" not in plain
    assert "hints, not conclusions" in hinted and "- oom_killed (strong):" in hinted and "k8s-001, log-002" in hinted


class Roles:
    roles = {"signal_analyst": Role("signal_analyst", "errors", ("logs",), 5, 60, 5, "b")}

    def get(self, n):
        return self.roles.get(n)

    def names(self):
        return set(self.roles)

    def list_available_roles(self, caps):
        return list(self.roles.values())


async def test_dispatcher_runs_analyzers_on_what_the_investigator_retrieved(db, journal, fixtures_dir):
    inc = await db.fetchval("INSERT INTO incidents(title,severity,service) VALUES('t','high','checkout-api') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", inc)
    gw = SimpleGateway(ProviderRegistry([FixtureProvider.for_scenario(fixtures_dir, "oom_killed")]))

    async def investigator(env, inp, *, wave, incident_brief):
        ctx = CallContext(run_id=env.run_id, incident_id=env.incident_id, agent_id=inp.agent_id, role=inp.role_name)
        await env.gateway.call(ctx, "k8s_get", {"kind": "pod"})               # goes through the recorder
        uri = f"db://findings/{env.run_id}/{wave}/{inp.agent_id}"
        await db.store_blob(uri, "---\nagent_id: x\n---\n## Summary\nDeploy did it.\n")
        await db.execute("INSERT INTO findings(run_id,wave,agent_id,role,purpose,status,strength,storage_uri,citations)"
                         " VALUES($1,$2,$3,$4,'p','succeeded','strong',$5,$6)", env.run_id, wave, inp.agent_id,
                         inp.role_name, uri, ["deploy-001"])
        return FindingRef(inp.agent_id, inp.role_name, wave, "succeeded", "strong", uri, citations=["deploy-001"])

    def respond(req):
        if req.purpose == "triage":
            return TriageDecision(mode="single", inputs=[InvestigatorTask(agent_id="sa_e", role_name="signal_analyst",
                                                                       purpose="errors")], rationale="r")
        if req.purpose == "synthesis":
            return decision(("Deploy a1b2c3d regressed checkout", ["sa_e"], ["deploy-001"]))
        raise AssertionError(req.purpose)

    llm = FakeLLM(responder=respond)
    env = AgentEnv(db, journal, llm, gw, Roles(), Settings(verify_mode="off"), run, inc)
    rep = await run_investigation(env, "checkout-api restarting", "high", ["checkout-api"], run_subagent=investigator)
    assert [(v.kind, v.status) for v in rep.signals] == [("oom_killed", "unaddressed")]
    assert rep.confidence == "moderate" and rep.verification is None
    synth_prompt = next(c for c in llm.calls if c.purpose == "synthesis").messages[0].content
    assert "- oom_killed (strong)" in synth_prompt
    ev = await db.fetchrow("SELECT payload FROM run_events WHERE run_id=$1 AND kind='analyzers.signals'", run)
    assert ev["payload"]["signals"][0]["kind"] == "oom_killed" and ev["payload"]["records"] == 4

    off = AgentEnv(db, journal, FakeLLM(responder=respond), gw, Roles(),
                   Settings(verify_mode="off", analyzer_mode="off"), run, inc)
    await db.execute("DELETE FROM findings WHERE run_id=$1", run)
    rep_off = await run_investigation(off, "checkout-api restarting", "high", ["checkout-api"], run_subagent=investigator)
    assert rep_off.signals == [] and rep_off.confidence == "strong"

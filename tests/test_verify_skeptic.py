"""Skeptic pass + verification effect: it can only lower confidence, and any failure means `unverified`."""
from __future__ import annotations

import asyncio

import pytest
from hypothesis import given, settings as hsettings, strategies as st
from test_analyzers_kubernetes import records

from nightwatch import verify as verify_pkg
from nightwatch.agents.contracts import AgentEnv
from nightwatch.config import Settings
from nightwatch.llm import FakeLLM, tool_response
from nightwatch.providers import FixtureProvider, ProviderRegistry
from nightwatch.providers.simple_gateway import SimpleGateway
from nightwatch.synthesis import HypothesisDraft, StoredFinding, SynthesisOutput, build_report, compute_confidence
from nightwatch.synthesis.report import confidence_rank
from nightwatch.verify import Verification, verify

FINDINGS = [StoredFinding("sa_chg", "change_analyst", 0, "succeeded", "strong", "p", ["deploy-001", "k8s-001"]),
            StoredFinding("sa_rt", "state_inspector", 0, "succeeded", "moderate", "p", ["k8s-001", "log-002"])]
DECISION = SynthesisOutput(summary="s", hypotheses=[HypothesisDraft(
    statement="Deploy a1b2c3d (cart cache v2) raised memory use", supporting_agents=["sa_chg"],
    citations=["deploy-001", "k8s-001"], reasoning="PRIVATE-INVESTIGATOR-REASONING")])
WINDOW = {"service": "checkout-api", "start": "2026-03-02T13:00:00Z", "end": "2026-03-02T14:10:00Z"}
REFUTE = {"verdict": "refuted", "objections": ["memory was already at the limit before the deploy"],
          "checks": [{"tool": "logs_query", "result": "contradicts", "record_ids": ["log-002", "FABRICATED-9"]}],
          "alternative": {"statement": "Cache warm-up of 41k entries exceeds the 256Mi limit", "citations": ["log-002"]}}


@pytest.fixture
async def make_env(db, journal, fixtures_dir):
    inc = await db.fetchval("INSERT INTO incidents(title,severity,service) VALUES('t','high','checkout-api') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", inc)
    gw = SimpleGateway(ProviderRegistry([FixtureProvider.for_scenario(fixtures_dir, "oom_killed")]))

    def make(llm, mode="live", **kw):
        return AgentEnv(db, journal, llm, gw, None, Settings(verify_mode=mode, **kw), run, inc)
    return make, run, gw


async def run_verify(env, severity="high", report=None):
    rep = report or build_report(FINDINGS, DECISION)
    return rep, await verify(env, rep, FINDINGS, records("oom_killed"), incident_brief="checkout-api restarting",
                             services=["checkout-api"], severity=severity)


async def test_refutation_with_a_cited_record_caps_at_weak_and_shows_alternative(make_env, db):
    make, run, gw = make_env
    llm = FakeLLM([tool_response("logs_query", WINDOW), tool_response("report_verification", REFUTE)])
    rep, v = await run_verify(make(llm))
    assert v.verdict == "refuted" and v.source == "both" and v.mode == "live"
    assert v.checks[0].record_ids == ["log-002"] and v.checks[0].args_hash                 # fabricated id dropped
    assert gw.calls == [("logs_query", WINDOW)]
    first = llm.calls[0]
    assert first.purpose == "skeptic" and first.tool_choice == "any" and first.tools[0].name == "report_verification"
    assert "restart_service" not in {t.name for t in first.tools}                          # read-only tools only
    kickoff = first.messages[0].content
    assert "Deploy a1b2c3d" in kickoff and "deploy-001, k8s-001" in kickoff
    assert "PRIVATE-INVESTIGATOR-REASONING" not in kickoff                                # isolation
    final = build_report(FINDINGS, DECISION, verification=v)
    assert rep.confidence == "strong" and final.confidence == "weak"
    assert "capped at weak: verification verdict refuted" in final.confidence_reasons
    assert final.hypotheses[0].supporting_agents == ["skeptic"] and final.hypotheses[0].strength == "weak"
    assert [h.rank for h in final.hypotheses] == [1, 2] and final.hypotheses[1].statement.startswith("Deploy a1b2c3d")
    md = final.to_markdown()
    assert "## Verification" in md and "**Verdict:** refuted (both; applied to confidence)" in md
    kinds = [r["kind"] for r in await db.fetch("SELECT kind FROM run_events WHERE run_id=$1 ORDER BY id", run)]
    assert kinds[-2:] == ["verify.started", "verify.finished"]


async def test_refutation_without_an_existing_record_is_only_weakened(make_env):
    make, _, _ = make_env
    bogus = {**REFUTE, "checks": [{"tool": "logs_query", "result": "contradicts", "record_ids": ["NOPE"]}],
             "alternative": {"statement": "aliens", "citations": ["NOPE"]}}
    _, v = await run_verify(make(FakeLLM([tool_response("report_verification", bogus)])))
    assert v.verdict == "weakened" and v.alternative is None
    assert any("treated as weakened" in n for n in v.notes) and any("alternative hypothesis dropped" in n for n in v.notes)
    assert build_report(FINDINGS, DECISION, verification=v).confidence == "moderate"


async def test_skeptic_error_is_unverified_and_caps_at_moderate(make_env):
    make, _, _ = make_env
    _, v = await run_verify(make(FakeLLM([RuntimeError("model down")])))
    assert v.verdict == "unverified" and any("model down" in n for n in v.notes)
    rep = build_report(FINDINGS, DECISION, verification=v)
    assert rep.confidence == "moderate" and "capped at moderate: verification verdict unverified" in rep.confidence_reasons


async def test_skeptic_timeout_is_unverified(make_env, monkeypatch):
    make, _, _ = make_env

    async def slow(*a, **k):
        raise asyncio.TimeoutError()
    monkeypatch.setattr(verify_pkg, "run_skeptic", slow)
    _, v = await run_verify(make(FakeLLM()))
    assert v.verdict == "unverified" and any("timed out" in n for n in v.notes)


async def test_no_verdict_or_turn_limit_is_unverified(make_env):
    make, _, _ = make_env
    _, v = await run_verify(make(FakeLLM([tool_response("report_verification", {})])))
    assert v.verdict == "unverified"
    looping = FakeLLM(responder=lambda req: tool_response("logs_query", WINDOW))
    _, v2 = await run_verify(make(looping))
    assert v2.verdict == "unverified" and len(looping.calls) == 8 and looping.calls[-1].tools[0].name == "report_verification"


async def test_holds_leaves_confidence_alone(make_env):
    make, _, _ = make_env
    _, v = await run_verify(make(FakeLLM([tool_response("report_verification",
                                                        {"verdict": "holds", "objections": [], "checks": []})])))
    assert v.verdict == "holds"
    rep = build_report(FINDINGS, DECISION, verification=v)
    assert rep.confidence == "strong" and "verification: the leading hypothesis held up" in rep.confidence_reasons


async def test_shadow_mode_reports_but_does_not_apply(make_env):
    make, _, _ = make_env
    _, v = await run_verify(make(FakeLLM([RuntimeError("x")]), mode="shadow"))
    rep = build_report(FINDINGS, DECISION, verification=v)
    assert v.mode == "shadow" and rep.confidence == "strong"
    assert "shadow: analyzers/verification would set confidence to moderate" in rep.confidence_reasons
    assert "shadow: not applied to confidence" in rep.to_markdown()


async def test_off_low_severity_and_weak_reports_are_not_verified(make_env):
    make, _, _ = make_env
    llm = FakeLLM()
    assert (await run_verify(make(llm, mode="off")))[1] is None
    assert (await run_verify(make(llm), severity="low"))[1] is None
    weak = build_report([StoredFinding("sa_chg", "change_analyst", 0, "succeeded", "weak", "p", ["deploy-001"])], DECISION)
    assert (await run_verify(make(llm), report=weak))[1] is None
    assert llm.calls == []


async def test_cancellation_is_not_swallowed(make_env):
    make, _, _ = make_env

    def cancel(req):
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run_verify(make(FakeLLM([cancel])))


async def test_verify_max_seconds_is_clamped(monkeypatch):
    assert Settings().verify_max_seconds == 90 and Settings().verify_mode == "shadow"
    monkeypatch.setenv("VERIFY_MAX_SECONDS", "5000")
    monkeypatch.setenv("VERIFY_MODE", "bogus")
    s = Settings.from_env()
    assert s.verify_max_seconds == 300 and s.verify_mode == "shadow"


verdicts = st.sampled_from(["holds", "weakened", "refuted", "unverified"])
strengths = st.sampled_from(["strong", "moderate", "weak", "inconclusive", None])


@hsettings(max_examples=200, deadline=None)
@given(top=strengths, gap=st.booleans(), unfinished=st.booleans(), verdict=verdicts)
def test_verification_never_raises_confidence(top, gap, unfinished, verdict):
    fs = [StoredFinding("a", "r", 0, "succeeded", top or "weak", "p", ["x"])]
    if gap:
        fs.append(StoredFinding("b", "r", 0, "timeout", None, "p", []))
    base, _ = compute_confidence(fs, top, unfinished=unfinished)
    with_v, _ = compute_confidence(fs, top, unfinished=unfinished, verification=Verification(verdict=verdict, mode="live"))
    assert confidence_rank(with_v) <= confidence_rank(base)


async def test_dispatcher_runs_verification_after_the_last_wave(make_env, db):
    from test_analyzers_confidence import Roles, decision
    from nightwatch.agents.contracts import FindingRef
    from nightwatch.dispatch import run_investigation
    from nightwatch.models import InvestigatorTask, TriageDecision
    make, run, gw = make_env

    async def investigator(env, inp, *, wave, incident_brief):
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
        if req.purpose == "skeptic":
            return tool_response("report_verification", {"verdict": "holds", "objections": [], "checks": []})
        raise AssertionError(req.purpose)

    env = AgentEnv(db, make(None).journal, FakeLLM(responder=respond), gw, Roles(), Settings(verify_mode="live"),
                   run, make(None).incident_id)
    rep = await run_investigation(env, "checkout-api restarting", "high", ["checkout-api"], run_subagent=investigator)
    assert rep.verification is not None and rep.verification.verdict == "holds" and rep.verification.source == "skeptic"
    assert rep.confidence == "strong" and "## Verification" in rep.to_markdown()
    built = await db.fetchrow("SELECT payload FROM run_events WHERE run_id=$1 AND kind='report.built'", run)
    assert built["payload"]["verification"] == "holds"

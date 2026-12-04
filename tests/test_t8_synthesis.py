"""T8: synthesis + dispatcher. Reports ship despite failed branches; confidence is computed; errors end partial."""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio
from hypothesis import given, settings as hsettings, strategies as st

from nightwatch.agents.contracts import AgentEnv, FindingRef, Role
from nightwatch.config import Settings
from nightwatch.db import Database
from nightwatch.dispatch import run_investigation
from nightwatch.journal import Journal
from nightwatch.llm import FakeLLM, LLMError
from nightwatch.models import SubAgentInput, TriageDecision
from nightwatch.synthesis import (HypothesisDraft, StoredFinding, SynthesisOutput, TimelineDraft, build_report,
                                  compute_confidence, confidence_rank, render_findings, synthesize)

ROLES = ["signal_analyst", "change_analyst", "state_inspector", "runbook_reader", "history_reader", "generalist"]


class Registry:
    def __init__(self):
        self.roles = {n: Role(n, f"{n} role", ("logs",), 10, 60, 5, "b") for n in ROLES}

    def get(self, n):
        return self.roles.get(n)

    def names(self):
        return set(self.roles)

    def list_available_roles(self, caps):
        return list(self.roles.values())


def doc(agent, status, strength, cites, summary="Summary line.", ruled="- ruled out the cache", follow=()):
    fu = "\n".join(f"  - {f}" for f in follow)
    return (f"---\nagent_id: {agent}\npurpose: p\nstatus: {status}\ntools_used: [logs_query]\ncitations: {cites}\n"
            f"self_assessed_strength: {strength}\nfollow_ups_suggested:{(chr(10) + fu) if fu else ' []'}\n---\n"
            f"## Summary\n{summary}\n## Evidence\n- e\n## Reasoning\n- r\n## What I ruled out\n{ruled}\n")


async def put_finding(db, run_id, wave, agent, role, status, strength, cites=(), body="auto", error=None, uri="auto"):
    if uri == "auto":
        uri = f"db://findings/{run_id}/{wave}/{agent}"
    if body == "auto":
        body = doc(agent, status, strength or "inconclusive", list(cites), summary=f"{agent} found something")
    if body is not None and uri:
        await db.store_blob(uri, body)
    await db.execute(
        "INSERT INTO findings(run_id,wave,agent_id,role,purpose,status,strength,storage_uri,error_message,citations)"
        " VALUES($1,$2,$3,$4,'p',$5,$6,$7,$8,$9) ON CONFLICT (run_id,wave,agent_id) DO NOTHING",
        run_id, wave, agent, role, status, strength, uri, error, list(cites))


@pytest_asyncio.fixture(scope="session")
async def iso_db(database_url):
    """Private database in the shared test cluster: other suites TRUNCATE the shared one concurrently,
    and run ids collide across suites, so this suite keeps its own."""
    name = f"nw_t8_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    await admin.execute(f'CREATE DATABASE "{name}"')
    parts = urlsplit(database_url)
    database = await Database.connect(urlunsplit(parts._replace(path="/" + name)), max_size=10)
    await database.migrate()
    yield database
    await database.close()
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.close()


@pytest_asyncio.fixture
async def db(iso_db):
    await iso_db.reset()
    return iso_db


@pytest.fixture
def journal(db):
    return Journal(db)


@pytest.fixture
async def env_factory(db, journal):
    inc = await db.fetchval("INSERT INTO incidents(title,severity,service) VALUES('t','high','api') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", inc)

    def make(llm, settings=None):
        gw = SimpleNamespace(available_capabilities=lambda: {"logs"})
        return AgentEnv(db=db, journal=journal, llm=llm, gateway=gw, roles=Registry(),
                        settings=settings or Settings(), run_id=run, incident_id=inc)
    return make, run


def scripted_subagent(db, spec):
    """spec: {agent_id: (status, strength, cites)}. Writes rows+bodies like the real runner would."""
    async def fake(env, inp, *, wave, incident_brief):
        status, strength, cites = spec.get(inp.agent_id, ("succeeded", "moderate", ["r1"]))
        await put_finding(db, env.run_id, wave, inp.agent_id, inp.role_name, status, strength, cites,
                          body=None if status in ("timeout", "failed") else "auto",
                          error="boom" if status == "failed" else None,
                          uri=None if status in ("timeout", "failed") else "auto")
        return FindingRef(inp.agent_id, inp.role_name, wave, status, strength, None, citations=list(cites))
    return fake


def responder(plan_inputs, synth):
    def r(req):
        if req.purpose == "triage":
            return TriageDecision(mode="fanout", inputs=plan_inputs, rationale="r")
        if req.purpose == "synthesis":
            return synth(req) if callable(synth) else synth
        raise AssertionError(req.purpose)
    return r


PLAN3 = [SubAgentInput(agent_id="sa_err", role_name="signal_analyst", purpose="errors"),
         SubAgentInput(agent_id="sa_chg", role_name="change_analyst", purpose="changes"),
         SubAgentInput(agent_id="sa_rt", role_name="state_inspector", purpose="runtime")]
SECTIONS = ["## Root-cause hypotheses (ranked)", "## Timeline", "## Evidence", "## What was ruled out",
            "## Not checked", "## Next actions"]


async def test_timeout_and_inconclusive_still_ship_report_with_gaps_and_capped_confidence(db, env_factory):
    make, run = env_factory
    synth = SynthesisOutput(
        summary="Bad deploy caused the OOM.", rationale="done",
        hypotheses=[HypothesisDraft(statement="Deploy 42 raised memory use", supporting_agents=["sa_err", "ghost"],
                                    citations=["log:1", "FABRICATED"], reasoning="logs show OOMKilled")],
        timeline=[TimelineDraft(when="10:00", event="deploy 42", citation="deploy:42")],
        next_actions=["Roll back deploy 42"])
    spec = {"sa_err": ("succeeded", "strong", ["log:1"]), "sa_chg": ("timeout", None, []),
            "sa_rt": ("inconclusive", "inconclusive", [])}
    env = make(FakeLLM(responder=responder(PLAN3, synth)))
    rep = await run_investigation(env, "api OOMKilled", "high", ["api"], run_subagent=scripted_subagent(db, spec))
    assert not rep.partial and rep.unfinished_reason is None
    assert confidence_rank(rep.confidence) <= confidence_rank("moderate")
    assert {g.agent_id for g in rep.not_checked} == {"sa_chg", "sa_rt"}
    assert next(g for g in rep.not_checked if g.agent_id == "sa_chg").status == "timeout"
    h = rep.hypotheses[0]
    assert h.supporting_agents == ["sa_err"] and h.citations == ["log:1"] and h.strength == "strong"
    md = rep.to_markdown()
    assert all(s in md for s in SECTIONS) and "sa_chg" in md.split("## Not checked")[1]
    d = rep.to_dict()
    assert d["confidence"] == rep.confidence and d["hypotheses"][0]["rank"] == 1
    assert [e.agent_id for e in rep.evidence] == ["sa_err"]
    assert any(a.startswith("Roll back") for a in rep.next_actions)


async def test_all_strong_complete_run_is_strong(db, env_factory):
    make, _ = env_factory
    spec = {k: ("succeeded", "strong", [f"c{k}"]) for k in ("sa_err", "sa_chg", "sa_rt")}
    synth = SynthesisOutput(summary="s", hypotheses=[HypothesisDraft(statement="h", supporting_agents=["sa_err", "sa_chg"])])
    rep = await run_investigation(make(FakeLLM(responder=responder(PLAN3, synth))), "x", "high", ["api"],
                                  run_subagent=scripted_subagent(db, spec))
    assert rep.confidence == "strong" and not rep.not_checked
    assert set(rep.hypotheses[0].citations) == {"csa_err", "csa_chg"}   # filled from the stored findings


async def test_synthesis_raising_ends_run_with_partial_report(db, env_factory):
    make, run = env_factory
    spec = {"sa_err": ("succeeded", "strong", ["log:1"]), "sa_chg": ("succeeded", "moderate", ["x:1"]),
            "sa_rt": ("succeeded", "weak", ["y:1"])}

    def boom(req):
        raise LLMError("synthesis model down")
    env = make(FakeLLM(responder=responder(PLAN3, boom)))
    rep = await run_investigation(env, "x", "high", ["api"], run_subagent=scripted_subagent(db, spec))
    assert rep.partial and rep.unfinished_reason == "error"
    assert len(rep.evidence) == 3                        # stored findings are not lost
    assert confidence_rank(rep.confidence) <= confidence_rank("moderate")
    assert any("synthesis model down" in g.reason for g in rep.not_checked)
    assert "PARTIAL REPORT" in rep.to_markdown()
    kinds = [e["kind"] for e in await env.journal.events(run)]
    assert "dispatch.error" in kinds and "report.built" in kinds


async def test_garbage_synthesis_output_is_an_error_not_a_crash(db, env_factory):
    make, _ = env_factory
    env = make(FakeLLM(responder=responder(PLAN3, lambda req: {"needs_more_research": "maybe-ish", "hypotheses": 7})))
    rep = await run_investigation(env, "x", "high", ["api"], run_subagent=scripted_subagent(db, {}))
    assert rep.unfinished_reason == "error" and rep.evidence


async def test_subagent_that_raises_becomes_failed_branch_siblings_unaffected(db, env_factory):
    make, _ = env_factory
    good = scripted_subagent(db, {})

    async def flaky(env, inp, *, wave, incident_brief):
        if inp.agent_id == "sa_chg":
            raise RuntimeError("runner bug")
        return await good(env, inp, wave=wave, incident_brief=incident_brief)
    rep = await run_investigation(make(FakeLLM(responder=responder(PLAN3, SynthesisOutput(summary="s")))), "x", "high",
                                  ["api"], run_subagent=flaky)
    assert not rep.partial and len(rep.evidence) == 2
    assert [g.agent_id for g in rep.not_checked] == []  # no stored row for the crashed one...
    assert rep.investigators == 2                        # ...and the report only reflects stored findings


async def test_triage_failure_still_investigates_with_single_general(db, env_factory):
    make, _ = env_factory
    seen = []

    async def fake(env, inp, *, wave, incident_brief):
        seen.append((inp.agent_id, inp.role_name))
        return await scripted_subagent(db, {})(env, inp, wave=wave, incident_brief=incident_brief)

    def r(req):
        if req.purpose == "triage":
            raise LLMError("triage down")
        return SynthesisOutput(summary="s")
    rep = await run_investigation(make(FakeLLM(responder=r)), "x", "high", ["api"], run_subagent=fake)
    assert seen == [("sa_generalist", "generalist")] and rep.evidence


async def test_two_waves_followups_go_through_same_filters_and_stop_at_max(db, env_factory):
    make, run = env_factory
    seen: list[tuple[int, str, str]] = []
    base = scripted_subagent(db, {})

    async def fake(env, inp, *, wave, incident_brief):
        seen.append((wave, inp.agent_id, inp.role_name))
        return await base(env, inp, wave=wave, incident_brief=incident_brief)

    followups = ([SubAgentInput(agent_id="sa_err", role_name="signal_analyst", purpose="dup of wave 0 id"),
                  SubAgentInput(agent_id="h", role_name="hallucinated_role"),
                  SubAgentInput(agent_id="t", role_name="history_reader", purpose="tickets")] +
                 [SubAgentInput(agent_id=f"g{i}", role_name="generalist") for i in range(10)])
    calls = []

    def synth(req):
        calls.append(1)
        return SynthesisOutput(needs_more_research=True, follow_up_inputs=followups, summary="s")   # always wants more
    s = Settings(max_followups=3)
    env = make(FakeLLM(responder=responder(PLAN3, synth)), s)
    rep = await run_investigation(env, "x", "high", ["api"], run_subagent=fake)
    assert len(calls) == s.max_synthesis_waves == 2 and rep.waves == 2
    wave1 = [(a, r) for w, a, r in seen if w == 1]
    assert len(wave1) == 3                                             # max_followups
    assert "hallucinated_role" not in [r for _, r in wave1]            # unknown role dropped
    ids = [a for _, a, _ in seen]
    assert len(ids) == len(set(ids))                                   # ids unique across waves (renamed)
    ev = [e["payload"] for e in await env.journal.events(run, "triage.filter")]
    assert {p["stage"] for p in ev} == {"triage", "followup_1"}
    assert [e["kind"] for e in await env.journal.events(run) if e["kind"] == "synthesis.followups_ignored"]


async def test_followups_with_only_invalid_roles_end_research(db, env_factory):
    make, run = env_factory
    synth = SynthesisOutput(needs_more_research=True, summary="s",
                            follow_up_inputs=[SubAgentInput(agent_id="z", role_name="nope")])
    rep = await run_investigation(make(FakeLLM(responder=responder(PLAN3, synth))), "x", "high", ["api"],
                                  run_subagent=scripted_subagent(db, {}))
    assert rep.waves == 1 and rep.investigators == 3


async def test_row_with_status_but_no_body_gets_synthetic_stanza(db, env_factory):
    make, run = env_factory
    await put_finding(db, run, 0, "a1", "signal_analyst", "succeeded", "strong", ["c1"])
    await put_finding(db, run, 0, "a2", "change_analyst", "failed", None, uri=None, body=None, error="runner exploded")
    await put_finding(db, run, 0, "a3", "state_inspector", "succeeded", "weak", ["c3"], uri="db://findings/missing", body=None)
    captured = {}

    def synth(req):
        captured["user"] = req.messages[0].content
        return SynthesisOutput(summary="s")
    await synthesize(make(FakeLLM(responder=synth)), "brief", 0)
    text = captured["user"]
    assert "a2" in text and "body unavailable (no stored body)" in text and "runner exploded" in text
    assert "a3" in text and "body unavailable (body missing from blob store)" in text
    assert "a1 found something" in text


async def test_body_fetch_exception_does_not_hide_other_findings(db, env_factory):
    make, run = env_factory
    await put_finding(db, run, 0, "ok", "signal_analyst", "succeeded", "strong", ["c1"])
    await put_finding(db, run, 0, "bad", "change_analyst", "succeeded", "weak", ["c2"])
    env = make(FakeLLM(responder=lambda req: SynthesisOutput(summary="s")))
    real = db.load_blob

    async def flaky(uri):
        if uri.endswith("/bad"):
            raise ConnectionError("blob store down")
        return await real(uri)
    db.load_blob = flaky
    try:
        res = await synthesize(env, "brief", 0)
    finally:
        del db.load_blob
    by = {f.agent_id: f for f in res.findings}
    assert by["ok"].body and "ConnectionError" in by["bad"].body_error


def test_findings_text_is_capped_dropping_weakest_oldest_first_and_keeping_citations():
    big = "x" * 3000
    fs = [StoredFinding(f"s{i}", "signal_analyst", 0, "succeeded", "strong", citations=[f"strong-{i}"],
                        body=doc(f"s{i}", "succeeded", "strong", [f"strong-{i}"], summary=big)) for i in range(2)]
    fs += [StoredFinding(f"w{i}", "change_analyst", 0, "succeeded", "weak", citations=[f"weak-{i}"],
                         body=doc(f"w{i}", "succeeded", "weak", [f"weak-{i}"], summary=big)) for i in range(3)]
    fs.append(StoredFinding("old", "state_inspector", 0, "succeeded", "weak", citations=["old-1"],
                            body=doc("old", "succeeded", "weak", ["old-1"], summary=big)))
    cap = 8000
    text, reduced = render_findings(fs, cap)
    assert len(text) <= cap
    assert big in text                                   # strong findings stay in full
    assert "strong-0" in text and "weak-0" in text       # citations kept even for reduced stanzas
    assert "w0" in reduced and "s0" not in reduced and "s1" not in reduced
    tiny, _ = render_findings(fs, 1000)
    assert len(tiny) <= 1000


@hsettings(max_examples=100, deadline=None)
@given(n=st.integers(0, 12), cap=st.integers(1000, 20000), size=st.integers(0, 4000))
def test_render_cap_is_a_hard_guarantee(n, cap, size):
    fs = [StoredFinding(f"a{i}", "r", i % 2, "succeeded", ["strong", "moderate", "weak", None][i % 4],
                        citations=[f"c{i}"], body="## Summary\n" + "y" * size) for i in range(n)]
    text, _ = render_findings(fs, cap)
    assert len(text) <= cap


_strengths = st.sampled_from(["strong", "moderate", "weak", "inconclusive", None])
_statuses = st.sampled_from(["succeeded", "failed", "timeout", "cancelled", "inconclusive", "running"])


@hsettings(max_examples=200, deadline=None)
@given(items=st.lists(st.tuples(_statuses, _strengths), max_size=8), unfinished=st.booleans())
def test_confidence_is_computed_and_capped(items, unfinished):
    fs = [StoredFinding(f"a{i}", "r", 0, s, st_) for i, (s, st_) in enumerate(items)]
    drafts = [HypothesisDraft(statement="h", supporting_agents=[f.agent_id for f in fs])] if fs else []
    rep = build_report(fs, SynthesisOutput(hypotheses=drafts), unfinished_reason="error" if unfinished else None)
    any_bad = any(f.status != "succeeded" or f.strength in ("inconclusive", None) for f in fs)
    if any_bad or unfinished or not fs:
        assert confidence_rank(rep.confidence) <= confidence_rank("moderate")
    best = max((confidence_rank(f.strength) for f in fs if f.usable), default=0)
    assert confidence_rank(rep.confidence) <= best           # never above the best real finding
    conf, _ = compute_confidence(fs, rep.hypotheses[0].strength if rep.hypotheses else None, unfinished=unfinished)
    assert conf == rep.confidence


def test_report_without_findings_or_decision_is_valid_and_complete():
    rep = build_report([], None, incident_brief="x", unfinished_reason="error", error_note="boom")
    md = rep.to_markdown()
    assert all(s in md for s in SECTIONS) and rep.confidence == "inconclusive" and rep.partial
    assert rep.to_dict()["not_checked"]


def test_model_cannot_self_declare_confidence_or_fabricate_support():
    f = StoredFinding("a", "r", 0, "succeeded", "weak", citations=["c1"], body=doc("a", "succeeded", "weak", ["c1"]))
    out = SynthesisOutput.model_validate({"hypotheses": [{"statement": "h", "supporting_agents": ["a"],
                                                          "citations": ["c1"], "confidence": "strong"}], "confidence": "strong"})
    rep = build_report([f], out)
    assert rep.confidence == "weak" and rep.hypotheses[0].strength == "weak"

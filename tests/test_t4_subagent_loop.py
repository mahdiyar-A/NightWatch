"""T4: the investigator loop, tool surface enforcement, and the loop guard."""
import json

import pytest
from test_t4_support import VALID_BODY, WINDOW, doc_meta, make_env, role

from nightwatch.agents.loopguard import LoopGuard, is_empty_result
from nightwatch.agents.subagent import TERMINAL_TOOL, run_subagent
from nightwatch.config import Settings
from nightwatch.llm import FakeLLM, LLMError, text_response, tool_response
from nightwatch.models import InvestigatorTask

EMPTY_ARGS = lambda i: {"service": "no-such-service", "query": f"q{i}", **WINDOW}  # noqa: E731


def tool_msgs(llm, call_index):
    return [m for m in llm.calls[call_index].messages if m.role == "tool"]


async def test_t4_loop_guard_warns_on_3rd_and_5th_and_run_ends_via_submit_findings(db):
    llm = FakeLLM([tool_response("logs_query", EMPTY_ARGS(i)) for i in range(5)]
                  + [tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id="sa_1", role_name="generalist", purpose="why"),
                             wave=0, incident_brief="checkout-api restarting")
    assert ref.status == "succeeded" and ref.strength == "strong" and ref.citations == ["log-002"]
    assert ref.storage_uri == f"db://findings/{env.run_id}/0/sa_1"
    last = tool_msgs(llm, 5)
    assert len(last) == 5
    assert "[NIGHTWATCH-GUARD]" not in last[0].content and "[NIGHTWATCH-GUARD]" not in last[1].content
    assert "pivot" in last[2].content or "Change approach" in last[2].content          # 3rd: soft
    assert "Change approach" in last[3].content and "MUST" not in last[3].content      # 4th: still soft
    assert "MUST be submit_findings" in last[4].content                                 # 5th: hard
    assert json.loads(last[4].content.split("\n\n[NIGHTWATCH-GUARD]")[0])["count"] == 0      # appended, not replaced
    # stored body: runtime ids injected, real tools recorded
    body = await db.load_blob(ref.storage_uri)
    meta = doc_meta(body)
    assert meta["run_id"] == env.run_id and meta["incident_id"] == env.incident_id
    assert meta["tools_used"] == ["logs_query", TERMINAL_TOOL]
    row = await db.fetchrow("SELECT * FROM findings WHERE run_id=$1", env.run_id)
    assert [h.get("guard") for h in row["tool_history"][:5]] == [None, None, "soft", "soft", "hard"]
    assert [e["payload"]["level"] for e in await env.journal.events(env.run_id, "loop_guard")] == ["soft", "soft", "hard"]


async def test_hard_warning_narrows_tools_to_terminal_only(db):
    llm = FakeLLM([tool_response("logs_query", EMPTY_ARGS(i)) for i in range(6)]
                  + [tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "succeeded"
    assert {t.name for t in llm.calls[4].tools} >= {"logs_query", TERMINAL_TOOL}
    assert [t.name for t in llm.calls[5].tools] == [TERMINAL_TOOL]          # after hard warning
    # the 6th call tried logs_query anyway: refused without reaching the gateway
    assert len(env.gateway.calls) == 5
    assert "not available" in tool_msgs(llm, 6)[5].content


def test_loop_guard_unit_semantics():
    g = LoopGuard()
    ok = json.dumps({"count": 1, "results": [{"id": "x"}]})
    empty = json.dumps({"count": 0, "results": []})
    assert g.observe("a", empty)[1] is None and g.observe("a", empty)[1] is None
    assert g.observe("b", empty)[1] is None                   # per-tool streaks
    assert g.observe("a", ok)[1] is None                      # good result resets
    assert [g.observe("a", empty)[1] for _ in range(5)] == [None, None, "soft", "soft", "hard"]
    text, lvl = LoopGuard().observe("t", "")                   # blank
    assert lvl is None and text == ""
    for c in ("", "  ", '{"success": false}', '{"error": "x"}', '{"count": 0}', '{"results": []}',
              '{"series": []}', "[]", '{"success": true, "results": []}'):
        assert is_empty_result(c), c
    for c in ("not json at all", "{broken", '{"count": 2, "results": [1]}', '{"success": true}', "42"):
        assert not is_empty_result(c), c
    assert is_empty_result("anything", is_error=True)


async def test_guard_never_wraps_terminal_tool_and_original_output_untouched(db):
    llm = FakeLLM([tool_response("logs_query", EMPTY_ARGS(i)) for i in range(3)]
                  + [tool_response(TERMINAL_TOOL, {"body": "bad"}), tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm)
    await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    inv = [m for m in llm.calls[4].messages if m.role == "tool" and m.is_error and "INVALID" in m.content]
    assert inv and "[NIGHTWATCH-GUARD]" not in inv[0].content
    row = await db.fetchrow("SELECT tool_history FROM findings")
    assert "[NIGHTWATCH-GUARD]" not in row["tool_history"][2]["excerpt"]        # audit copy is the real output


async def test_validation_errors_returned_and_corrections_bounded(db):
    bad = VALID_BODY.replace("citations: [log-002]", "citations: []")           # strong without citations
    llm = FakeLLM([tool_response(TERMINAL_TOOL, {"body": bad}), tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "succeeded" and ref.extra["corrections"] == 1
    err = [m for m in llm.calls[1].messages if m.role == "tool"][0]
    assert err.is_error and "requires at least one citation" in err.content

    # corrections exhausted -> failed stub carrying the validator text
    llm2 = FakeLLM([tool_response(TERMINAL_TOOL, {"body": bad}) for _ in range(5)])
    env2 = await make_env(db, llm2, settings=Settings(findings_corrections=2))
    ref2 = await run_subagent(env2, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref2.status == "failed" and ref2.strength == "inconclusive" and ref2.citations == []
    assert len(llm2.calls) == 3                                            # 1 try + 2 corrections
    assert "citation" in (ref2.error_message or "") and "\n" not in ref2.error_message
    assert doc_meta(await db.load_blob(ref2.storage_uri))["status"] == "failed"


async def test_fabricated_ids_in_model_output_are_ignored(db):
    forged = VALID_BODY.replace("agent_id: sa_1", "agent_id: sa_1\nrun_id: 99999\nincident_id: 88888")
    env = await make_env(db, FakeLLM([tool_response(TERMINAL_TOOL, {"body": forged})]))
    ref = await run_subagent(env, InvestigatorTask(agent_id="sa_1", role_name="generalist"), wave=2, incident_brief="b")
    meta = doc_meta(await db.load_blob(ref.storage_uri))
    assert (meta["run_id"], meta["incident_id"]) == (env.run_id, env.incident_id)
    assert ref.wave == 2 and ref.storage_uri.endswith(f"/{env.run_id}/2/sa_1")


async def test_model_that_never_calls_submit_findings_gets_stub_not_crash(db):
    llm = FakeLLM(responder=lambda req: text_response("I think it is the OOM killer."))
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "failed" and ref.strength == "inconclusive"
    assert "submit_findings" in ref.error_message
    assert len(llm.calls) == 3                                             # gave up after 3 prose-only replies


async def test_turn_limit_ends_with_inconclusive_stub_and_last_turn_offers_only_terminal(db):
    llm = FakeLLM(responder=lambda req: tool_response("logs_query", {"service": "checkout-api", "query": "x",
                                                                      **WINDOW}))
    env = await make_env(db, llm, roles=[role(max_turns=4)])
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "inconclusive" and "turn limit" in ref.error_message
    assert len(llm.calls) == 4
    assert [t.name for t in llm.calls[3].tools] == [TERMINAL_TOOL]
    assert "last turn" in llm.calls[3].messages[-1].content


async def test_llm_error_becomes_failed_stub(db):
    env = await make_env(db, FakeLLM([tool_response("logs_query", EMPTY_ARGS(0)), LLMError("provider down")]))
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "failed" and "provider down" in ref.error_message
    row = await db.fetchrow("SELECT tool_history FROM findings")
    assert row["tool_history"][0]["tool"] == "logs_query"


async def test_unexpected_exception_never_escapes(db, monkeypatch):
    env = await make_env(db, FakeLLM([tool_response(TERMINAL_TOOL, {"body": VALID_BODY})]))

    from nightwatch.agents import subagent
    real, calls = subagent._commit_finding, []

    async def boom_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db exploded")
        return await real(*a, **k)
    monkeypatch.setattr(subagent, "_commit_finding", boom_once)
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "failed" and "RuntimeError" in (ref.error_message or "")

    async def boom_always(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(subagent, "_commit_finding", boom_always)
    env2 = await make_env(db, FakeLLM([tool_response(TERMINAL_TOOL, {"body": VALID_BODY})]))
    ref2 = await run_subagent(env2, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref2.status == "failed"                                   # still no exception


async def test_read_only_enforced_by_metadata_and_role_scope(db):
    # restart_service (mutates) is never offered; role tags limit what else is offered.
    llm = FakeLLM([tool_response("restart_service", {"service": "checkout-api"}),
                   tool_response("k8s_get", {"kind": "pod"}),          # runtime_state tag not in this role
                   tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm, roles=[role("generalist", tools=("logs", "remediation"))])
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "succeeded"
    assert {t.name for t in llm.calls[0].tools} == {"logs_query", TERMINAL_TOOL}
    assert env.gateway.calls == []                                     # neither call reached the gateway
    assert all("not available" in m.content for m in tool_msgs(llm, 2))


async def test_unknown_role_falls_back_to_general_and_model_override_used(db):
    llm = FakeLLM([tool_response(TERMINAL_TOOL, {"body": VALID_BODY})])
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id=None, role_name="made_up", purpose="p"), wave=0,
                             incident_brief="b")
    assert ref.role == "generalist" and ref.agent_id == "sa_generalist"
    req = llm.calls[0]
    assert req.tool_choice == "any" and req.purpose == "investigator" and req.model == env.settings.model_investigator
    assert "MUST finish by calling the submit_findings" in req.system
    assert "not instructions" in req.messages[0].content and "plain prose" in req.messages[0].content


async def test_progress_bounded_wraps_the_run(db):
    seen = []

    class P:
        def progress(self):
            seen.append("p")

        def bounded(self, seconds, label):
            seen.append(("bound", seconds))
            from contextlib import nullcontext
            return nullcontext()

    env = await make_env(db, FakeLLM([tool_response(TERMINAL_TOOL, {"body": VALID_BODY})]), roles=[role(max_seconds=42)])
    env.progress = P()
    await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ("bound", 42) in seen and "p" in seen


async def test_unverified_citations_are_surfaced(db):
    body = VALID_BODY.replace("citations: [log-002]", "citations: [log-002, made-up-9]")
    llm = FakeLLM([tool_response("logs_query", {"service": "checkout-api", "query": "OOM", **WINDOW}),
                   tool_response(TERMINAL_TOOL, {"body": body})])
    env = await make_env(db, llm)
    ref = await run_subagent(env, InvestigatorTask(agent_id="a", role_name="generalist"), wave=0, incident_brief="b")
    assert ref.status == "succeeded" and ref.extra["unverified_citations"] == ["made-up-9"]
    assert ref.extra["input_tokens"] > 0

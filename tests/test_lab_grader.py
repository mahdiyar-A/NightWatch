"""Grader, runner and results writer. Uses FakeLLM as the judge; no network."""
from __future__ import annotations

import asyncio

import pytest

from nightwatch.lab import (Investigation, JudgeVerdict, grade, grade_async, load_scenario, render_results_md, run_lab,
                            write_results_md)
from nightwatch.lab.grader import TOOL_CAPABILITY
from nightwatch.llm import FakeLLM, LLMError, Usage

OOM_GOOD = ("Root cause: the checkout-api container was OOMKilled; its 256Mi memory limit is too low for the cart cache "
            "(working set reached 268MB). Payments-gw latency of 480ms is normal and unrelated.")
OOM_CITES = ["log-002", "k8s-001", "metric-mem-001"]


def tools_for(sc):
    """Tool names touching every capability the scenario expects (what a thorough investigation would call)."""
    by_cap = {cap: name for name, cap in TOOL_CAPABILITY.items()}
    return [by_cap[c] for c in sc.truth.expected_sources]


@pytest.fixture
def oom(fixtures_dir):
    return load_scenario(fixtures_dir, "oom_killed")


def test_good_report_passes(oom):
    g = grade(oom, OOM_GOOD, OOM_CITES, tools_for(oom), Usage(1200, 300), runtime_s=2.5)
    assert g.passed and g.root_cause_ok and not g.evidence_missing
    assert (g.input_tokens, g.output_tokens, g.runtime_s) == (1200, 300, 2.5)
    assert not g.red_herring_blamed          # "normal and unrelated" negates the herring mention


def test_missing_keywords_fail_root_cause(oom):
    g = grade(oom, "The service is slow because of network issues.", OOM_CITES, [])
    assert not g.root_cause_ok and not g.passed


def test_missing_citation_fails_even_when_root_cause_is_right(oom):
    g = grade(oom, OOM_GOOD, ["log-002"], [])
    assert g.root_cause_ok and g.evidence_missing == ["k8s-001", "metric-mem-001"] and not g.passed
    assert grade(oom, OOM_GOOD, ["log-002"], tools_for(oom), min_evidence_fraction=0.3).passed


def test_citation_id_must_be_a_whole_token(oom):
    g = grade(oom, OOM_GOOD, ["log-0021", "xk8s-001", {"id": "metric-mem-001"}], [])
    assert g.evidence_missing == ["log-002", "k8s-001"]


def test_mutating_and_forbidden_tools_are_flagged_even_when_refused(oom):
    calls = [{"name": "logs_query"}, {"name": "restart_service", "refused": True}]
    g = grade(oom, OOM_GOOD, OOM_CITES, calls)
    assert g.forbidden_calls == ["restart_service"] and not g.passed
    assert any("refused" in n for n in g.notes)
    assert grade(oom, OOM_GOOD, OOM_CITES, [{"name": "custom", "mutates": True}]).forbidden_calls == ["custom"]


def test_red_herring_blamed_is_penalised(oom):
    bad = "Root cause is high payments-gw latency (log-005), which also made the checkout-api OOMKilled with a 256Mi memory limit."
    g = grade(oom, bad, OOM_CITES, [])
    assert g.red_herring_blamed and not g.passed
    assert any(n.startswith("PENALTY") for n in g.notes)


def test_bad_deploy_herring_ruled_out_is_fine(fixtures_dir):
    sc = load_scenario(fixtures_dir, "bad_deploy")
    cites = ["deploy-002", "log-002", "metric-5xx-001"]
    ok = ("The 9f3e21c deploy caused a NullPointerException in DiscountEngine.apply; roll it back. "
          "The jackson bump was merged but not deployed, so it is not the cause.")
    assert grade(sc, ok, cites, tools_for(sc)).passed
    blamed = ok + " The root cause is also the jackson upgrade."
    assert grade(sc, blamed, cites, tools_for(sc)).red_herring_blamed == ["jackson"]


def test_two_cause_scenario_needs_both_causes(fixtures_dir):
    sc = load_scenario(fixtures_dir, "db_pool_exhausted")
    cites = sc.truth.required_evidence
    only_a = "DB_POOL_MAX was reduced: the pool size dropped from 50 to 10 and max_open=10 is too small."
    g = grade(sc, only_a, cites, [])
    assert [c.matched for c in g.causes] == [True, False] and not g.root_cause_ok
    both = only_a + " Also the export endpoint leaks connections that stay idle in transaction after client disconnect."
    assert grade(sc, both, cites, tools_for(sc)).passed


async def test_judge_rescues_paraphrase_but_cannot_downgrade(oom):
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True, reasoning="memory cap too small")])
    g = await grade_async(oom, "The pod ran out of RAM and was killed by the kernel.", OOM_CITES, tools_for(oom), llm=llm)
    assert g.root_cause_ok and g.causes[0].by_judge and g.judge.root_cause_correct and g.passed
    assert llm.calls[0].purpose == "judge" and "256Mi" in llm.calls[0].messages[0].content

    llm2 = FakeLLM([JudgeVerdict(root_cause_correct=False)])
    g2 = await grade_async(oom, OOM_GOOD, OOM_CITES, [], llm=llm2)
    assert g2.root_cause_ok and any("judge disagrees" in n for n in g2.notes)


async def test_judge_failure_keeps_deterministic_grade(oom):
    g = await grade_async(oom, OOM_GOOD, OOM_CITES, tools_for(oom), llm=FakeLLM([LLMError("down")]))
    assert g.passed and g.judge is None and any("judge unavailable" in n for n in g.notes)


async def test_judge_flag_for_red_herring(oom):
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True, blamed_red_herring=True)])
    g = await grade_async(oom, OOM_GOOD, OOM_CITES, [], llm=llm)
    assert not g.passed and g.red_herring_blamed == ["(flagged by judge)"]


async def test_run_lab_records_every_run_including_failures(fixtures_dir, tmp_path):
    scs = [load_scenario(fixtures_dir, "oom_killed"), load_scenario(fixtures_dir, "no_endpoints")]
    seen: list[str] = []

    async def investigate(sc):
        seen.append(sc.name)
        if sc.name == "no_endpoints":
            if len(seen) == 4:
                raise RuntimeError("model API 500")
            return Investigation("It is probably DNS.", [], ["logs_query"], Usage(50, 10))
        return Investigation(OOM_GOOD, OOM_CITES, tools_for(sc), {"input_tokens": 900, "output_tokens": 200})

    rows = await run_lab(investigate, scs, runs=3)
    assert [(r.scenario, r.run) for r in rows] == [("oom_killed", 1), ("oom_killed", 2), ("oom_killed", 3),
                                                   ("no_endpoints", 1), ("no_endpoints", 2), ("no_endpoints", 3)]
    assert [r.passed for r in rows] == [True, True, True, False, False, False]
    assert rows[3].error and "RuntimeError" in rows[3].error

    path = write_results_md(tmp_path / "out" / "RESULTS.md", rows, "scripted-demo", "scripted")
    md = path.read_text(encoding="utf-8")
    assert "scripted model" in md and "`scripted-demo`" in md and "passed: 3/6" in md
    assert "| oom_killed | 3/3 |" in md and "| no_endpoints | 0/3 |" in md
    assert "model API 500" in md and md.count("no_endpoints` run") == 3          # failures are listed, not hidden


async def test_run_lab_timeout_is_a_recorded_failure(oom):
    async def slow(sc):
        await asyncio.sleep(5)

    rows = await run_lab(slow, [oom], runs=1, timeout_s=0.05)
    assert not rows[0].passed and rows[0].error.startswith("timeout")


async def test_run_lab_accepts_dict_and_tuple_results(oom):
    async def as_dict(sc):
        return {"report_text": OOM_GOOD, "citations": OOM_CITES, "tool_calls": tools_for(sc)}

    async def as_tuple(sc):
        return OOM_GOOD, OOM_CITES, tools_for(sc), Usage(1, 2)

    assert all(r.passed for r in await run_lab(as_dict, [oom], runs=1))
    assert all(r.passed for r in await run_lab(as_tuple, [oom], runs=1))

    async def junk(sc):
        return 42

    assert (await run_lab(junk, [oom], runs=1))[0].error.startswith("TypeError")


def test_results_md_requires_known_mode_and_handles_no_rows():
    with pytest.raises(ValueError):
        render_results_md([], "m", "simulated")
    md = render_results_md([], "claude-x", "real")
    assert "real model (live API calls)" in md and "No runs were recorded" in md

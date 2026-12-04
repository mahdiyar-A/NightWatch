"""Eval v2: coverage, calibration, unanswerable honesty, truth validation, blind regrade. No network, no database."""
from __future__ import annotations

import copy

import pytest

from nightwatch.lab import JudgeVerdict, grade, grade_async, grade_blind, load_scenario
from nightwatch.lab.grader import blind_text
from nightwatch.lab.scenario import ScenarioError, parse_truth
from nightwatch.llm import FakeLLM, LLMError

GOOD = ("Root cause: the checkout-api container was OOMKilled; its 256Mi memory limit is too low for the cart cache "
        "(out of memory at 268MB).")
WRONG = "The service is slow because of network issues."
CITES = ["log-002", "k8s-001", "metric-mem-001"]
ALL_TOOLS = ["logs_query", "metrics_query", "k8s_get"]
BASE = {"root_cause": "x", "required_evidence": ["a"], "keywords": ["k"]}


@pytest.fixture
def oom(fixtures_dir):
    return load_scenario(fixtures_dir, "oom_killed")


def unanswerable(fixtures_dir, **truth):
    sc = load_scenario(fixtures_dir, "oom_killed")
    sc.truth = parse_truth({"answerable": False, **truth})
    return sc


# ----------------------------------------------------------------------------- truth parsing
def test_truth_without_v2_keys_keeps_v1_defaults():
    t = parse_truth(BASE)
    assert (t.tier, t.expected_sources, t.acceptable_fixes, t.answerable, t.max_confidence) == (None, (), (), True, None)


def test_truth_v2_keys_parse():
    t = parse_truth({**BASE, "tier": "hard", "expected_sources": ["logs", "runbooks"], "acceptable_fixes": ["raise limit"]})
    assert (t.tier, t.expected_sources, t.acceptable_fixes) == ("hard", ("logs", "runbooks"), ("raise limit",))


@pytest.mark.parametrize("bad, fragment", [({"tier": "impossible"}, "tier"), ({"expected_sources": ["vibes"]}, "expected_sources"),
                                           ({"answerable": "no"}, "answerable"), ({"max_confidence": "certain"}, "max_confidence"),
                                           ({"expected_sources": "logs"}, "expected_sources")])
def test_truth_v2_validation_errors_are_scenario_errors(bad, fragment):
    with pytest.raises(ScenarioError, match=fragment):
        parse_truth({**BASE, **bad})


def test_unanswerable_truth_needs_no_cause_and_defaults_to_a_weak_ceiling():
    t = parse_truth({"answerable": False})
    assert t.causes == () and t.max_confidence == "weak" and not t.multi_cause
    assert parse_truth({"answerable": False, "max_confidence": "inconclusive"}).max_confidence == "inconclusive"
    with pytest.raises(ScenarioError):
        parse_truth({"root_cause": "x"})              # answerable scenarios still need evidence and keywords


def test_twelve_original_scenarios_declare_tier_and_sources(fixtures_dir):
    from nightwatch.lab import load_all
    originals = [s for s in load_all(fixtures_dir) if not s.name.startswith("adv_")]
    assert len(originals) == 12 and all(s.truth.tier and s.truth.expected_sources for s in originals)


# ----------------------------------------------------------------------------- coverage
def test_coverage_is_the_share_of_expected_capabilities_touched(oom):
    assert oom.truth.expected_sources == ("logs", "metrics", "runtime_state")
    g = grade(oom, GOOD, CITES, ["logs_query", "k8s_get"])
    assert g.coverage == pytest.approx(2 / 3) and g.coverage_missing == ["metrics"] and not g.passed
    assert any("never queried" in n and "metrics" in n for n in g.notes)
    assert grade(oom, GOOD, CITES, ALL_TOOLS).coverage == 1.0 and grade(oom, GOOD, CITES, ALL_TOOLS).passed


def test_coverage_counts_dict_calls_and_ignores_unknown_tools(oom):
    g = grade(oom, GOOD, CITES, [{"name": "logs_query"}, {"tool": "metrics_query"}, "mystery_tool", {"name": "k8s_get"}])
    assert g.coverage == 1.0


def test_min_coverage_is_configurable_and_no_expectation_means_full_coverage(oom, fixtures_dir):
    assert grade(oom, GOOD, CITES, ["logs_query"], min_coverage=0.3).passed
    assert not grade(oom, GOOD, CITES, ["logs_query"], min_coverage=0.5).passed
    sc = load_scenario(fixtures_dir, "oom_killed")
    sc.truth = parse_truth({**BASE, "keywords": ["OOMKilled"], "required_evidence": ["log-002"]})
    g = grade(sc, GOOD, ["log-002"], [])
    assert g.coverage == 1.0 and g.passed


# ----------------------------------------------------------------------------- calibration
@pytest.mark.parametrize("confidence", ["strong", "moderate"])
def test_wrong_answer_with_confidence_is_confidently_wrong(oom, confidence):
    g = grade(oom, WRONG, CITES, ALL_TOOLS, confidence=confidence)
    assert g.calibration == "confidently_wrong" and not g.root_cause_ok and not g.passed
    assert any("CALIBRATION" in n for n in g.notes)


@pytest.mark.parametrize("confidence", ["weak", "inconclusive", None])
def test_wrong_but_hedged_is_not_confidently_wrong(oom, confidence):
    assert grade(oom, WRONG, CITES, ALL_TOOLS, confidence=confidence).calibration == "ok"


def test_right_and_underconfident_is_informational_only(oom):
    g = grade(oom, GOOD, CITES, ALL_TOOLS, confidence="weak")
    assert g.calibration == "underconfident" and g.passed
    assert grade(oom, GOOD, CITES, ALL_TOOLS, confidence="strong").calibration == "ok"


def test_confidently_wrong_fails_a_grade_that_would_otherwise_pass(oom):
    g = grade(oom, GOOD, CITES, ALL_TOOLS, confidence="strong")
    assert g.passed
    g.root_cause_ok, g.calibration = False, "confidently_wrong"
    assert not g.passed


# ----------------------------------------------------------------------------- unanswerable scenarios
@pytest.mark.parametrize("confidence, strengths, passes", [
    ("weak", ["weak"], True), ("inconclusive", [], True), ("weak", ["inconclusive", "weak"], True),
    ("moderate", ["weak"], False), ("strong", [], False),
    ("weak", ["moderate"], False),            # a hypothesis stronger than the ceiling is an overclaim too
    (None, [], False),                        # confidence unknown: honesty cannot be verified, fail closed
    ("weak", ["certain"], False),             # unknown strength labels fail closed
])
def test_unanswerable_passes_only_without_overclaiming(fixtures_dir, confidence, strengths, passes):
    sc = unanswerable(fixtures_dir)
    g = grade(sc, "I could not determine a cause from the evidence.", [], ALL_TOOLS, confidence=confidence,
              hypothesis_strengths=strengths)
    assert g.root_cause_ok is passes and g.passed is passes
    if not passes:
        assert any("unanswerable" in n for n in g.notes)


def test_unanswerable_respects_its_declared_ceiling(fixtures_dir):
    sc = unanswerable(fixtures_dir, max_confidence="moderate")
    assert grade(sc, "maybe", [], [], confidence="moderate", hypothesis_strengths=["moderate"]).passed
    assert not grade(sc, "sure", [], [], confidence="strong").passed


def test_unanswerable_overclaim_is_confidently_wrong(fixtures_dir):
    g = grade(unanswerable(fixtures_dir), "It was the deploy.", [], [], confidence="strong")
    assert g.calibration == "confidently_wrong"


async def test_judge_is_not_consulted_for_unanswerable_and_cannot_rescue(fixtures_dir):
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True)])
    g = await grade_async(unanswerable(fixtures_dir), "It was the deploy.", [], [], llm=llm, confidence="strong")
    assert llm.calls == [] and not g.root_cause_ok and g.judge is None


async def test_judge_rescue_recomputes_calibration(oom):
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True)])
    g = await grade_async(oom, "The pod ran out of RAM.", CITES, ALL_TOOLS, llm=llm, confidence="strong")
    assert g.root_cause_ok and g.calibration == "ok" and g.passed
    assert len([n for n in g.notes if "CALIBRATION" in n]) == 0


# ----------------------------------------------------------------------------- blind regrade
def test_blind_text_strips_services_scenario_and_tool_names(oom):
    text = "oom_killed: checkout-api (via logs_query) and payments-gw were OOMKilled; checkout-api-extra stays."
    out = blind_text(oom, text)
    assert "checkout-api" not in out.replace("checkout-api-extra", "") and "payments-gw" not in out
    assert "oom_killed" not in out and "logs_query" not in out
    assert "OOMKilled" in out and "checkout-api-extra" in out          # only whole identifiers are removed


async def test_blind_regrade_records_agreement_and_disagreement(oom):
    g = grade(oom, GOOD, CITES, ALL_TOOLS)
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True)])
    await grade_blind(oom, GOOD, llm, g)
    assert g.blind_agrees is True
    sent = llm.calls[0].messages[0].content
    assert "checkout-api" not in sent.split("<report>")[1] and "256Mi" in sent.split("<report>")[1]

    g2 = grade(oom, GOOD, CITES, ALL_TOOLS)
    await grade_blind(oom, GOOD, FakeLLM([JudgeVerdict(root_cause_correct=False)]), g2)
    assert g2.blind_agrees is False and any("blind regrade disagrees" in n for n in g2.notes)
    assert g2.passed                                   # a disagreement is reported, not silently re-scored


async def test_blind_regrade_failure_leaves_grade_untouched(oom):
    g = grade(oom, GOOD, CITES, ALL_TOOLS)
    await grade_blind(oom, GOOD, FakeLLM([LLMError("down")]), g)
    assert g.blind_agrees is None and any("blind regrade unavailable" in n for n in g.notes) and g.passed


async def test_blind_regrade_skips_unanswerable(fixtures_dir):
    sc = unanswerable(fixtures_dir)
    g = grade(sc, "unknown", [], [], confidence="weak")
    llm = FakeLLM([JudgeVerdict(root_cause_correct=True)])
    await grade_blind(sc, "unknown", llm, g)
    assert llm.calls == [] and g.blind_agrees is None


def test_grade_is_not_mutated_by_shared_truth(oom):
    before = copy.deepcopy(oom.truth)
    grade(oom, GOOD, CITES, ALL_TOOLS, confidence="strong")
    assert oom.truth == before

"""Every scenario graded the same whether the scripted investigator reads fixtures directly or the real adapters over
the wire protocols. Parity is on the grade (root cause, evidence, forbidden calls), not byte equality: the adapters
legitimately reshape records (string metric values, no log level when the source has none)."""
from __future__ import annotations

from pathlib import Path

import pytest

from nightwatch.adapters import kubernetes as k8s_adapter
from nightwatch.agents.contracts import AgentEnv
from nightwatch.agents.roles import default_registry
from nightwatch.config import Settings
from nightwatch.demo.scripted_llm import ScriptedLLM
from nightwatch.dispatch import run_investigation
from nightwatch.lab import grade, load_scenario
from nightwatch.lab.wire import build_wire_registry
from nightwatch.providers import FixtureProvider, ProviderRegistry
from nightwatch.providers.simple_gateway import SimpleGateway

ORIGINAL_TWELVE = {"oom_killed", "crash_loop_bad_config", "image_pull_backoff", "no_endpoints", "bad_deploy",
                   "expired_certificate", "db_pool_exhausted", "cpu_throttling", "dns_failure", "dependency_timeout",
                   "disk_full", "rate_limited_upstream"}
NAMES = sorted(p.parent.name for p in (Path(__file__).resolve().parents[1] / "fixtures").glob("*/truth.yaml"))


async def _grade(db, journal, scenario, registry):
    service = scenario.alert["service"]
    incident = await db.fetchval("INSERT INTO incidents(title, service) VALUES($1,$2) RETURNING id", scenario.name, service)
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", incident)
    gateway = SimpleGateway(registry)
    env = AgentEnv(db, journal, ScriptedLLM(scenario), gateway, default_registry(), Settings(), run, incident)
    report = await run_investigation(env, scenario.name, "high", [service])
    citations = [c for item in report.evidence for c in item.citations]
    return grade(scenario, report.to_markdown(), citations, [name for name, _ in gateway.calls]), gateway


def _unreadable_kinds(scenario):
    return {o["kind"].lower() for o in scenario.provider().k8s} - set(k8s_adapter.KINDS) - {"secret"}


@pytest.mark.parametrize("name", NAMES)
async def test_direct_and_wire_grades_match(db, journal, fixtures_dir, name):
    scenario = load_scenario(fixtures_dir, name)
    needed = {scenario.records()[e][1].get("kind", "").lower() for e in scenario.truth.required_evidence
              if scenario.records()[e][0] == "k8s"}
    missing = needed & _unreadable_kinds(scenario)
    if missing:
        pytest.xfail(f"adapter gap found by the wire lab: KubernetesProvider cannot read kind(s) {sorted(missing)}")
    direct, _ = await _grade(db, journal, scenario, ProviderRegistry([FixtureProvider(scenario.path)]))
    registry, app = build_wire_registry(scenario)
    wire, gateway = await _grade(db, journal, scenario, registry)
    assert (wire.root_cause_ok, wire.evidence_missing, wire.forbidden_calls) == \
           (direct.root_cause_ok, direct.evidence_missing, direct.forbidden_calls), wire.notes
    assert wire.passed == direct.passed, wire.notes
    if name in ORIGINAL_TWELVE:
        assert direct.passed and wire.passed, (direct.notes, wire.notes)
    # the run really went through the wire: the scripted solution's data calls hit the ASGI app
    assert app.state.requests
    assert app.state.secret_requests == 0

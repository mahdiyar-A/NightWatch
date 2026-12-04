from pathlib import Path

import pytest

from nightwatch.agents.contracts import AgentEnv
from nightwatch.agents.roles import default_registry
from nightwatch.config import Settings
from nightwatch.demo.scripted_llm import ScriptedLLM
from nightwatch.dispatch import run_investigation
from nightwatch.lab import grade, load_scenario
from nightwatch.providers import FixtureProvider, ProviderRegistry
from nightwatch.providers.simple_gateway import SimpleGateway


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(
    path.parent.name for path in (Path(__file__).resolve().parents[1] / 'fixtures').glob('*/truth.yaml')
))
async def test_scripted_investigation(db, journal, fixtures_dir, name):
    scenario = load_scenario(fixtures_dir, name)
    service = scenario.alert['service']
    incident = await db.fetchval('INSERT INTO incidents(title, service) VALUES($1,$2) RETURNING id', name, service)
    run = await db.fetchval('INSERT INTO runs(incident_id) VALUES($1) RETURNING id', incident)
    provider = FixtureProvider(scenario.path)
    gateway = SimpleGateway(ProviderRegistry([provider]))
    env = AgentEnv(db, journal, ScriptedLLM(scenario), gateway, default_registry(), Settings(), run, incident)
    report = await run_investigation(env, name, 'high', [service])
    text = report.to_markdown()
    citations = [c for item in report.evidence for c in item.citations]
    assert scenario.truth.root_cause in text
    assert set(scenario.truth.required_evidence) <= set(citations)
    result = grade(scenario, text, citations, [name for name, _ in gateway.calls], confidence=report.confidence,
                   hypothesis_strengths=[h.strength for h in report.hypotheses])      # needed by `answerable: false`
    assert result.passed, result.notes
    for evidence_id in scenario.truth.required_evidence:
        assert scenario.surfacing_call(evidence_id) in gateway.calls
    assert not report.partial

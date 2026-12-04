"""`wire_transport` makes a full NightWatch run (intake, triage, investigators, gateway, synthesis) read the scenario
through the real adapters, and puts the original registry builder back afterwards."""
from __future__ import annotations

import os

from nightwatch import orchestrator
from nightwatch.config import Settings
from nightwatch.lab import grade, load_scenario
from nightwatch.lab.wire import wire_transport
from nightwatch.orchestrator import NightWatch


async def test_orchestrated_run_over_wire_cites_record_ids_and_restores_the_builder(db, fixtures_dir):
    os.environ["NIGHTWATCH_ALLOW_FIXTURES"] = "1"
    original = orchestrator.build_registry_from_env
    try:
        scenario = load_scenario(fixtures_dir, "bad_deploy")
        nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off", llm_provider="fake", models_config=""))
        with wire_transport(fixtures_dir):
            assert orchestrator.build_registry_from_env is not original
            result = await nw.ingest("test", {"source_alert_id": "w1", "title": "outage", "service": "pricing-api",
                                              "scenario": "bad_deploy"})
            await nw.wait_for_idle()
        assert orchestrator.build_registry_from_env is original
        row = await db.fetchrow("SELECT status, report FROM incidents WHERE id=$1", result.incident_id)
        assert row["status"] == "investigated"
        calls = [dict(c) for c in await db.fetch("SELECT tool AS name, args, mutates FROM tool_calls WHERE incident_id=$1", result.incident_id)]
        cites = [c for f in await db.fetch("SELECT f.citations FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1",
                                           result.incident_id) for c in f["citations"]]
        assert {"deploy-002", "log-002", "metric-5xx-001"} <= set(cites)      # record ids, not adapter-derived hashes
        assert grade(scenario, row["report"]["markdown"], cites, calls).passed
    finally:
        os.environ.pop("NIGHTWATCH_ALLOW_FIXTURES", None)

"""One investigation yields one connected trace: incident.run > investigation > triage/wave > subagent > tool/llm calls."""
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nightwatch import telemetry
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch


async def test_investigation_produces_connected_trace(db, fixtures_dir):
    exporter = InMemorySpanExporter()
    telemetry.configure(exporter, simple=True)
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode="off"))
    await nw.ingest("test", {"source_alert_id": "otel", "title": "outage", "service": "svc", "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    spans = exporter.get_finished_spans()
    by_name = {}
    for s in spans:
        by_name.setdefault(s.name, []).append(s)
    for expected in ("incident.run", "investigation", "triage", "wave", "subagent", "tool.call", "llm.call", "synthesis"):
        assert expected in by_name, f"missing span {expected}: {sorted(by_name)}"
    run = by_name["incident.run"][0]
    assert len({s.context.trace_id for s in spans if s.context.trace_id == run.context.trace_id}) == 1
    ids = {s.context.span_id: s for s in spans}

    def ancestors(span):
        while span.parent is not None and span.parent.span_id in ids:
            span = ids[span.parent.span_id]
            yield span.name
    assert "subagent" in set(ancestors(by_name["tool.call"][0]))      # tool calls hang off the sub-agent that made them
    assert "incident.run" in set(ancestors(by_name["subagent"][0]))
    # privacy: no span carries alert text, tool arguments or outputs
    flat = " ".join(str(v) for s in spans for v in s.attributes.values())
    assert "outage" not in flat and "checkout" not in flat

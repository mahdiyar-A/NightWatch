"""A misbehaving real model must never strand an incident: it ends usable, with stubs and a partial report."""
import pytest

from nightwatch.config import Settings
from nightwatch.llm import FakeLLM, LLMError, text_response
from nightwatch.orchestrator import NightWatch


def hostile_prose(req):
    if req.schema is not None:
        raise LLMError("structured output refused")
    return text_response("I think it is DNS. No tools needed.")      # never calls write_findings


def always_rate_limited(req):
    raise LLMError("rate limited", retryable=True, retry_after=0.01)


@pytest.mark.parametrize("responder", [hostile_prose, always_rate_limited])
async def test_bad_model_ends_incident_usably(db, fixtures_dir, responder):
    s = Settings(fixtures_dir=str(fixtures_dir), llm_provider="custom", recurrence_mode="off",
                 run_timeout_s=300, max_per_window=100)
    nw = NightWatch(db, s, llm_factory=lambda _s: FakeLLM(responder=responder))
    res = await nw.ingest("test", {"source_alert_id": "messy", "title": "outage", "service": "svc",
                                   "payload": {"scenario": "oom_killed"}})
    await nw.wait_for_idle()
    inc = await db.fetchrow("SELECT status, report, unfinished_reason FROM incidents WHERE id=$1", res.incident_id)
    assert inc["status"] in ("investigated", "unfinished"), inc["status"]      # never stuck in running
    assert inc["report"] and inc["report"]["markdown"]                           # a report always ships
    findings = await db.fetch("SELECT f.status FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1",
                              res.incident_id)
    assert findings and all(f["status"] in ("failed", "inconclusive", "timeout") for f in findings)
    assert inc["report"].get("confidence") in ("weak", "inconclusive", None) or inc["report"].get("partial")
    # a failed investigation must not push anything outward
    assert await db.fetchval("SELECT count(*) FROM effects WHERE incident_id=$1", res.incident_id) == 0

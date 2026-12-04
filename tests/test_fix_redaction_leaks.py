"""Regression: secrets behind an encoding, a key name or an exception no longer survive redaction."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from nightwatch import metrics
from nightwatch.safety.redaction import redact, redact_obj

SECRET = "Zq8vK2mXp9LwR4tY"


def test_escaped_json_inside_a_log_line():
    tool_output = json.dumps({"results": [{"line": json.dumps({"user": "a", "password": SECRET})}]})
    out = redact(tool_output)
    assert SECRET not in out and "[REDACTED:" in out
    assert redact(out) == out                                     # idempotent


def test_doubly_escaped_json():
    inner = json.dumps({"api_token": SECRET})
    twice = json.dumps({"msg": json.dumps({"line": inner})})
    assert SECRET not in redact(twice)


def test_redact_obj_uses_the_key():
    out = redact_obj({"password": SECRET, "api_token": SECRET, "DB_PASS": SECRET, "headers": {"Authorization": "abc"},
                      "nested": [{"client_secret": "short"}]})
    dumped = json.dumps(out)
    assert SECRET not in dumped and "abc" not in dumped and "short" not in dumped
    assert redact_obj(out) == out


def test_redact_obj_keeps_metadata_keys():
    obj = {"secret_name": "db-creds", "max_tokens": 4096, "input_tokens": 12, "author": "alice",
           "token_count": "7", "rule_id": "generic-api-key", "passed": "yes", "bypass": "none"}
    assert redact_obj(obj) == obj


def test_name_value_pairs():
    env = {"env": [{"name": "DB_PASS", "value": SECRET}, {"name": "LOG_LEVEL", "value": "debug"}]}
    out = redact_obj(env)
    assert SECRET not in json.dumps(out) and out["env"][1]["value"] == "debug"
    # the same shape as text (adapter output serialised before redaction), plain and escaped
    assert SECRET not in redact(json.dumps(env))
    assert SECRET not in redact(json.dumps({"o": json.dumps(env)}))
    yaml_text = f"env:\n- name: DB_PASS\n  value: {SECRET}\n- name: LOG_LEVEL\n  value: debug\n"
    red = redact(yaml_text)
    assert SECRET not in red and "debug" in red


def test_kubernetes_env_value_with_unlisted_name():
    from nightwatch.adapters.kubernetes import clean
    pod = {"spec": {"containers": [{"env": [{"name": "DB_PASS", "value": SECRET}]}]}}
    assert SECRET not in redact(json.dumps(clean(pod)))


@pytest.mark.parametrize("text", [
    f"GET /login?user=a&password%3D{SECRET}&x=1",
    f"GET /login?user=a&password={SECRET.replace('K', '%4B')}&x=1",
    f"redirect=%2Fcb%3Fapi_key%3D{SECRET}",
])
def test_url_encoded_credentials(text):
    assert SECRET not in redact(text).replace("%4B", "K")


def test_base64_wrapped_credentials():
    blob = base64.b64encode(f"user=a password={SECRET}\n".encode()).decode()
    out = redact(f"config blob: {blob} end")
    assert blob not in out and "[REDACTED:base64-wrapped-secret]" in out
    assert redact(out) == out
    harmless = base64.b64encode(b"just some harmless log text here").decode()
    assert harmless in redact(f"x {harmless} y")


def test_views_fail_open_with_metric(monkeypatch):
    from nightwatch.safety import redaction
    metrics.reset()

    def boom(_):
        raise RuntimeError("bad view")
    monkeypatch.setattr(redaction, "_view_spans", boom)
    assert redact(f"password={SECRET}") == "password=[REDACTED:generic-api-key]"
    assert metrics.get("redaction_rule_errors", rule="encoded-views") == 1


def test_exception_recorded_on_span_is_type_and_redacted_message_only():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from nightwatch.telemetry import traced

    exp = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    tracer = tp.get_tracer("t")

    @traced("x")
    async def boom():
        raise RuntimeError(f"db auth failed: password={SECRET} " + "x" * 1000)

    orig = trace.get_tracer
    trace.get_tracer = lambda *a, **k: tracer
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(boom())
    finally:
        trace.get_tracer = orig
    events = [dict(e.attributes) for s in exp.get_finished_spans() for e in s.events]
    assert SECRET not in json.dumps(events)
    assert events and events[0]["exception.type"] == "RuntimeError"
    assert "exception.stacktrace" not in events[0] and len(events[0]["exception.message"]) <= 200


def test_scrubbing_exporter_cleans_bare_spans():
    # spans opened with a bare start_as_current_span (the SDK records the raw exception itself)
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from nightwatch.telemetry import ScrubbingExporter

    exp = InMemorySpanExporter()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(ScrubbingExporter(exp)))
    with pytest.raises(ValueError):
        with tp.get_tracer("t").start_as_current_span("incident.run"):
            raise ValueError(f"provider said: api_key={SECRET}")
    (span,) = exp.get_finished_spans()
    dumped = json.dumps([dict(e.attributes) for e in span.events]) + str(span.status.description)
    assert SECRET not in dumped and "Traceback" not in dumped
    assert span.events[0].attributes["exception.type"] == "ValueError"


async def test_journal_payloads_are_redacted(db, journal):
    await journal.append(5, "run.error", {"error": f"connect failed password={SECRET}", "api_token": SECRET})
    ev = await journal.events(5, "run.error")
    assert SECRET not in json.dumps(ev[0]["payload"])

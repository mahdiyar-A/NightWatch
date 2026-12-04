"""OpenTelemetry tracing: one trace per investigation (run -> triage -> wave -> sub-agent -> tool/LLM calls).

Uses only the OpenTelemetry API at call sites, so tracing is a no-op unless configured. Set
OTEL_EXPORTER_OTLP_ENDPOINT (standard OTel variable) to export over OTLP/HTTP to Tempo, Jaeger, Honeycomb,
Grafana Cloud, etc.; NIGHTWATCH_OTEL_CONSOLE=1 prints spans for local debugging. Span attributes never
contain alert text, tool arguments or tool output (those can hold secrets): only ids, names, sizes and statuses.
"""
from __future__ import annotations

import functools
import logging
import os
from typing import Any, Callable

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("nightwatch.telemetry")
_provider = None


def tracer() -> trace.Tracer:
    return trace.get_tracer("nightwatch")


def configure(span_exporter: Any = None, *, simple: bool = False) -> None:
    """Install (once) an SDK tracer provider and attach an exporter. Safe to call repeatedly; never raises."""
    global _provider
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor
        if _provider is None:
            _provider = TracerProvider(resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "nightwatch")}))
            trace.set_tracer_provider(_provider)
        exporters = []
        if span_exporter is not None:
            exporters.append((span_exporter, simple))
        elif os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            exporters.append((OTLPSpanExporter(), False))
        if os.getenv("NIGHTWATCH_OTEL_CONSOLE") == "1":
            exporters.append((ConsoleSpanExporter(), True))
        for exp, is_simple in exporters:
            _provider.add_span_processor(SimpleSpanProcessor(exp) if is_simple else BatchSpanProcessor(exp))
    except Exception:  # noqa: BLE001 - observability must never break the system it observes
        log.exception("telemetry configuration failed; continuing without tracing")


def traced(name: str, attrs: Callable[..., dict[str, Any]] | None = None,
           result_attrs: Callable[[Any], dict[str, Any]] | None = None):
    """Wrap an async function in a span. `attrs(*args, **kw)` and `result_attrs(result)` supply safe attributes."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            with tracer().start_as_current_span(name) as span:
                try:
                    if attrs:
                        _set(span, attrs(*a, **kw))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    out = await fn(*a, **kw)
                except BaseException as e:
                    span.set_status(Status(StatusCode.ERROR, type(e).__name__))
                    span.record_exception(e)
                    raise
                try:
                    if result_attrs:
                        _set(span, result_attrs(out))
                except Exception:  # noqa: BLE001
                    pass
                return out
        return wrapper
    return deco


def _set(span: trace.Span, d: dict[str, Any]) -> None:
    for k, v in d.items():
        if v is not None:
            span.set_attribute(k, v if isinstance(v, (str, bool, int, float)) else str(v))

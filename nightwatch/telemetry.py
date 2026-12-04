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
            exp = ScrubbingExporter(exp)
            _provider.add_span_processor(SimpleSpanProcessor(exp) if is_simple else BatchSpanProcessor(exp))
    except Exception:  # noqa: BLE001 - observability must never break the system it observes
        log.exception("telemetry configuration failed; continuing without tracing")


def traced(name: str, attrs: Callable[..., dict[str, Any]] | None = None,
           result_attrs: Callable[[Any], dict[str, Any]] | None = None):
    """Wrap an async function in a span. `attrs(*args, **kw)` and `result_attrs(result)` supply safe attributes."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            # record_exception=False: the SDK would otherwise attach the raw message and stack trace
            with tracer().start_as_current_span(name, record_exception=False, set_status_on_exception=False) as span:
                try:
                    if attrs:
                        _set(span, attrs(*a, **kw))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    out = await fn(*a, **kw)
                except BaseException as e:
                    span.set_status(Status(StatusCode.ERROR, type(e).__name__))
                    _record_exception(span, e)
                    raise
                try:
                    if result_attrs:
                        _set(span, result_attrs(out))
                except Exception:  # noqa: BLE001
                    pass
                return out
        return wrapper
    return deco


EXCEPTION_MESSAGE_CHARS = 200


def _safe_message(text: Any) -> str:
    try:
        from .safety.redaction import redact      # lazy: keeps telemetry importable on its own
        return redact(str(text))[:EXCEPTION_MESSAGE_CHARS]
    except Exception:  # noqa: BLE001
        return ""


class ScrubbingExporter:
    """Wraps every configured exporter. Spans opened outside `traced` (a bare
    `start_as_current_span`) still let the SDK record exceptions with the raw message, the stack
    trace and a `Type: message` status description; this rewrites those before anything leaves
    the process: exception events keep the type and a redacted, capped message, the status
    description is redacted and capped."""

    def __init__(self, inner: Any):
        self.inner = inner

    def export(self, spans):
        try:
            spans = [self._scrub(s) for s in spans]
        except Exception:  # noqa: BLE001 - drop rather than export unscrubbed
            log.warning("span scrubbing failed; dropping %d spans", len(spans))
            from opentelemetry.sdk.trace.export import SpanExportResult
            return SpanExportResult.FAILURE
        return self.inner.export(spans)

    def shutdown(self):
        return self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000):
        fn = getattr(self.inner, "force_flush", None)
        return fn(timeout_millis) if fn else True

    @staticmethod
    def _scrub(span):
        from opentelemetry.sdk.trace import Event, ReadableSpan
        events, changed = [], False
        for ev in span.events:
            if ev.name == "exception":
                attrs = dict(ev.attributes or {})
                clean = {"exception.type": str(attrs.get("exception.type", ""))[:100],
                         "exception.message": _safe_message(attrs.get("exception.message", "")),
                         "exception.escaped": bool(attrs.get("exception.escaped", False))}
                events.append(Event("exception", clean, ev.timestamp))
                changed = True
            else:
                events.append(ev)
        status = span.status
        if status is not None and status.description:
            status = Status(status.status_code, _safe_message(status.description))
            changed = True
        if not changed:
            return span
        return ReadableSpan(name=span.name, context=span.context, parent=span.parent, resource=span.resource,
                            attributes=span.attributes, events=events, links=span.links, kind=span.kind,
                            status=status, start_time=span.start_time, end_time=span.end_time,
                            instrumentation_scope=span.instrumentation_scope)


def _record_exception(span: trace.Span, e: BaseException) -> None:
    """Exception event with the type and a redacted, capped message; never the raw message or the
    stack trace (`span.record_exception` exports both, and DB/provider errors echo values)."""
    message = _safe_message(e)
    try:
        span.add_event("exception", {"exception.type": type(e).__name__, "exception.message": message,
                                     "exception.escaped": True})
    except Exception:  # noqa: BLE001
        pass


def _set(span: trace.Span, d: dict[str, Any]) -> None:
    for k, v in d.items():
        if v is not None:
            span.set_attribute(k, v if isinstance(v, (str, bool, int, float)) else str(v))

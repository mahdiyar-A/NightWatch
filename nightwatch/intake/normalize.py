"""Alert normalization and fingerprinting.

Sources disagree on field names (Alertmanager labels, PagerDuty payloads, Datadog events,
plain JSON). `normalize` maps the common spellings onto one shape and NEVER raises:
intake must not lose an alert because its payload is odd, so anything unparseable still
becomes an alert with a placeholder title and the raw body kept in `payload`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..models import SEVERITY_RANK
from ..util import canonical_json, sha256_hex

_WS = re.compile(r"\s+")

_ID_KEYS = ("source_alert_id", "alert_id", "id", "incident_key", "dedup_key", "fingerprint", "event_id")
_TITLE_KEYS = ("title", "summary", "name", "alertname", "message", "description", "text")
_SERVICE_KEYS = ("service", "service_name", "component", "app", "application", "job", "resource", "host")
_SEVERITY_KEYS = ("severity", "priority", "level", "urgency")

# Provider spellings -> canonical severity vocabulary (models.SEVERITY_RANK).
_SEVERITY_ALIASES = {
    "critical": "critical", "crit": "critical", "fatal": "critical", "emergency": "critical",
    "sev1": "critical", "sev0": "critical", "p1": "critical", "p0": "critical", "page": "critical",
    "high": "high", "error": "high", "major": "high", "sev2": "high", "p2": "high",
    "medium": "medium", "warning": "medium", "warn": "medium", "moderate": "medium", "sev3": "medium", "p3": "medium",
    "low": "low", "minor": "low", "sev4": "low", "p4": "low",
    "info": "info", "informational": "info", "ok": "info", "notice": "info", "debug": "info", "p5": "info",
}


@dataclass
class NormalizedAlert:
    source: str
    source_alert_id: str
    title: str
    service: str | None
    severity: str | None
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Free text used for similarity: title plus the service name."""
        return f"{self.title} {self.service or ''}".strip()


def normalize_title(title: str) -> str:
    return _WS.sub(" ", title or "").strip().lower()


def _first(sources: list[dict[str, Any]], keys: tuple[str, ...]) -> str | None:
    for src in sources:
        for k in keys:
            v = src.get(k)
            if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip():
                return str(v).strip()
    return None


def normalize_severity(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    return _SEVERITY_ALIASES.get(v) or (v if v in SEVERITY_RANK else None)


def strip_nul(value: Any) -> Any:
    """Postgres text/jsonb cannot hold U+0000; real alert bodies occasionally contain it."""
    if isinstance(value, str):
        # Postgres rejects U+0000, and lone UTF-16 surrogates (legal in JSON text) cannot be encoded as UTF-8.
        value = value.replace("\x00", "")
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            value = "".join("�" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)
        return value
    if isinstance(value, dict):
        # Cleaning can make two different keys equal (e.g. "" and a lone NUL). Visit keys in a fixed order so the
        # surviving value, and therefore the alert fingerprint, never depends on the order the sender listed them.
        return {strip_nul(k): strip_nul(v) for k, v in sorted(value.items(), key=lambda kv: repr(kv[0]))}
    if isinstance(value, list):
        return [strip_nul(v) for v in value]
    return value


def normalize(source: str, raw: Any) -> NormalizedAlert:
    src = strip_nul((source or "unknown")).strip().lower() or "unknown"
    raw = strip_nul(raw)
    payload: dict[str, Any] = raw if isinstance(raw, dict) else {"raw": raw}
    # Nested spots where monitoring tools put the interesting fields.
    layers = [payload]
    for nested in ("labels", "annotations", "tags", "details", "custom_details", "payload", "alert"):
        n = payload.get(nested)
        if isinstance(n, dict):
            layers.append(n)

    title = _first(layers, _TITLE_KEYS) or "(untitled alert)"
    service = _first(layers, _SERVICE_KEYS)
    severity = normalize_severity(_first(layers, _SEVERITY_KEYS))
    alert_id = _first([payload], _ID_KEYS)
    if alert_id is None:
        # No id from the source: derive one from the body so a retried identical payload is a
        # duplicate while two genuinely different payloads are not.
        alert_id = "h-" + sha256_hex(canonical_json(payload))[:24]
    return NormalizedAlert(src, alert_id, title[:500], service.lower()[:200] if service else None,
                           severity, payload)


def fingerprint(source: str, source_alert_id: str, title: str, service: str | None, org: str = "") -> str:
    """sha256(source + source_alert_id + normalized title + service); unit-separated so field
    boundaries cannot be forged by moving characters between fields."""
    parts = (source, source_alert_id, normalize_title(title), (service or "").strip().lower())
    if org and org != "default":      # another org's identical alert is not a duplicate of ours
        parts += (org,)
    return sha256_hex("\x1f".join(parts))

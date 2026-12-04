"""Shared types for the deterministic analyzers.

An analyzer is plain code over the records the investigators' read-only tools already returned in this run.
It never calls a tool or a model. Its output is a `Signal`: a named, typed observation with the record ids
that prove it, so the report can cite it and code can check whether the LLM's conclusion agrees with it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol

STRONG, MODERATE = "strong", "moderate"
MAX_EVIDENCE_IDS = 12


@dataclass(frozen=True)
class Signal:
    kind: str                     # e.g. oom_killed, crash_loop, cert_expired (see SIGNAL_KEYWORDS)
    evidence_ids: tuple[str, ...]
    first_seen: str | None
    service: str | None
    detail: str
    strength: str                 # strong = a direct status field or measured metric; moderate = log text match only


@dataclass
class Records:
    """Records returned by this run's tool calls, bucketed by what they describe. Each list holds the record
    dicts exactly as the tool returned them (after the gateway's redaction)."""
    logs: list[dict] = field(default_factory=list)
    metrics: list[dict] = field(default_factory=list)
    k8s: list[dict] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)
    other: list[dict] = field(default_factory=list)          # tickets, runbooks, anything unrecognised
    capability: dict[str, str] = field(default_factory=dict)  # record id -> capability tag of the tool that returned it

    def all(self) -> list[dict]:
        return [*self.logs, *self.metrics, *self.k8s, *self.changes, *self.other]

    def by_id(self) -> dict[str, dict]:
        return {r["id"]: r for r in self.all() if isinstance(r.get("id"), str)}

    def __len__(self) -> int:
        return len(self.all())


class Analyzer(Protocol):
    name: str

    def analyze(self, rec: Records) -> list[Signal]: ...


# ---- helpers shared by the analyzer modules ------------------------------------------------------------------

def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        d = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def record_ts(rec: dict) -> datetime | None:
    ts = parse_ts(rec.get("ts"))
    if ts is None and isinstance(rec.get("points"), list):
        ts = min((t for p in rec["points"] if isinstance(p, dict) and (t := parse_ts(p.get("ts")))), default=None)
    return ts


def as_dict(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def as_list(x: Any) -> list:
    return x if isinstance(x, list) else []


def num(x: Any) -> float | None:
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        try:
            return float(x.strip())
        except ValueError:
            return None
    return None


def point_values(rec: dict) -> list[float]:
    vals = []
    for p in as_list(rec.get("points")):
        v = num(as_dict(p).get("value"))
        if v is not None:
            vals.append(v)
    return vals


def log_text(rec: dict) -> str:
    return str(rec.get("message") or "")


def blob(rec: dict, limit: int = 4000) -> str:
    try:
        return json.dumps(rec, default=str)[:limit]
    except Exception:
        return ""


def k8s_kind(rec: dict) -> str:
    return str(rec.get("kind") or "").lower()


def container_states(rec: dict) -> list[dict]:
    """Every container-status-like dict of a pod record: the fixture shape keeps state/lastState on the status
    itself, the Kubernetes API shape nests them under containerStatuses / initContainerStatuses."""
    status = as_dict(rec.get("status"))
    out = [status]
    for key in ("containerStatuses", "initContainerStatuses"):
        out += [as_dict(c) for c in as_list(status.get(key))]
    return out


def reasons(cs: dict, state_key: str, phase: str) -> str:
    return str(as_dict(as_dict(cs.get(state_key)).get(phase)).get("reason") or "")


def make_signal(kind: str, hits: Iterable[tuple[dict, str]], detail: str) -> Signal | None:
    """One signal per kind from (record, strength) hits; strong if any hit is strong. Strong evidence first."""
    hits = [(r, s) for r, s in hits if isinstance(r.get("id"), str)]
    if not hits:
        return None
    hits.sort(key=lambda h: (h[1] != STRONG,))
    ids = tuple(dict.fromkeys(r["id"] for r, _ in hits))[:MAX_EVIDENCE_IDS]
    strength = STRONG if any(s == STRONG for _, s in hits) else MODERATE
    times = [t for r, _ in hits if (t := record_ts(r))]
    services = [str(r.get("service") or r.get("name") or "") for r, _ in hits]
    services = [s for s in services if s]
    service = max(set(services), key=services.count) if services else None
    return Signal(kind=kind, evidence_ids=ids, first_seen=min(times).isoformat() if times else None,
                  service=service, detail=detail, strength=strength)


def regex(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)

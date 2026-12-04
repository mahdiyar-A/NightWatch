"""Deterministic analyzers: code finds known failure signatures, the LLM explains.

`run_analyzers(records)` runs every analyzer over the records this run's tools returned and returns
`Signal`s. Those are fed to synthesis as hints and to the report, where code (not the model) decides whether
the leading hypothesis agrees with them (`SIGNAL_KEYWORDS`, cited ids) and caps confidence if it ignores one.
"""
from __future__ import annotations

import logging

from .. import metrics
from . import kubernetes, network, resources
from .base import MODERATE, STRONG, Analyzer, Records, Signal
from .records import RecordingGateway, ingest

log = logging.getLogger("nightwatch.analyzers")

ANALYZERS: list[Analyzer] = [*kubernetes.ANALYZERS, *network.ANALYZERS, *resources.ANALYZERS]

# Words a hypothesis statement must use to count as addressing a signal (lower-case substring match).
SIGNAL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "oom_killed": ("oom", "out of memory", "out-of-memory", "memory limit", "exit code 137"),
    "crash_loop": ("crash", "restart", "fails at startup", "exiting", "exit code"),
    "image_pull_failure": ("image", "pull", "manifest", "registry"),
    "no_endpoints": ("endpoint", "selector", "label", "no ready pod"),
    "cert_expired": ("certificate", "cert-manager", "tls", "x509", "expired"),
    "dns_failure": ("dns", "resolv", "coredns", "lookup", "name resolution"),
    "dependency_timeout": ("timeout", "timed out", "time out", "deadline", "upstream", "latency"),
    "rate_limited": ("rate limit", "rate-limit", "429", "quota", "too many requests"),
    "disk_full": ("disk", "volume", "space", "storage", "pvc"),
    "cpu_throttled": ("cpu", "throttl"),
    "db_pool_exhausted": ("pool", "connection"),
}


def run_analyzers(rec: Records) -> list[Signal]:
    """Every analyzer over `rec`. Never raises: an analyzer that fails is skipped and counted, because one
    buggy detector must not take the investigation (or the other detectors) down with it."""
    out: list[Signal] = []
    for a in ANALYZERS:
        try:
            out += [s for s in a.analyze(rec) if isinstance(s, Signal)]
        except Exception:
            log.exception("analyzer %s failed", getattr(a, "name", a))
            metrics.inc("analyzer_errors", analyzer=str(getattr(a, "name", "unknown")))
    out.sort(key=lambda s: (s.strength != STRONG, s.kind))
    return out


__all__ = ["ANALYZERS", "SIGNAL_KEYWORDS", "Analyzer", "Records", "RecordingGateway", "Signal", "STRONG",
           "MODERATE", "ingest", "run_analyzers"]

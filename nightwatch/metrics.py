"""Minimal in-process metrics registry rendered in Prometheus text format."""
from __future__ import annotations

import threading
from collections import defaultdict

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}


def _key(name: str, labels: dict[str, str] | None):
    return name, tuple(sorted((k, str(v)) for k, v in (labels or {}).items()))


def inc(name: str, value: float = 1.0, **labels: str) -> None:
    with _lock:
        _counters[_key(name, labels)] += value


def set_gauge(name: str, value: float, **labels: str) -> None:
    with _lock:
        _gauges[_key(name, labels)] = value


def get(name: str, **labels: str) -> float:
    with _lock:
        k = _key(name, labels)
        return _counters.get(k, _gauges.get(k, 0.0))


def total(name: str) -> float:
    with _lock:
        return sum(v for (n, _), v in _counters.items() if n == name)


def reset() -> None:
    with _lock:
        _counters.clear()
        _gauges.clear()


def render() -> str:
    lines: list[str] = []
    with _lock:
        for store in (_counters, _gauges):
            for (name, labels), v in sorted(store.items()):
                lab = ",".join(f'{k}="{val}"' for k, val in labels)
                lines.append(f"nightwatch_{name}{{{lab}}} {v}" if lab else f"nightwatch_{name} {v}")
    return "\n".join(lines) + "\n"

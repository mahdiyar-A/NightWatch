"""Static service dependency map -> relatedness score between two services."""
from __future__ import annotations

import logging
from collections import deque
from functools import lru_cache
from importlib import resources
from pathlib import Path

import yaml

log = logging.getLogger("nightwatch.correlation")

# Score by graph distance (undirected): same service, direct upstream/downstream, two hops.
HOP_SCORES = {0: 1.0, 1: 0.8, 2: 0.4}


class Topology:
    def __init__(self, dependencies: dict[str, list[str]] | None = None):
        self._adj: dict[str, set[str]] = {}
        for svc, deps in (dependencies or {}).items():
            a = str(svc).strip().lower()
            for d in deps or []:
                b = str(d).strip().lower()
                if a and b and a != b:
                    self._adj.setdefault(a, set()).add(b)
                    self._adj.setdefault(b, set()).add(a)

    @classmethod
    def from_yaml_text(cls, text: str) -> "Topology":
        data = yaml.safe_load(text) or {}
        deps = data.get("dependencies", data) if isinstance(data, dict) else {}
        return cls({k: v for k, v in deps.items() if isinstance(v, list)})

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Topology":
        """Load a map; the packaged default when no path is given. An unreadable or malformed
        file degrades to an empty map (same-service-only correlation) rather than failing
        intake: correlation is an optimisation, losing an alert is not acceptable."""
        try:
            if path is None:
                text = resources.files("nightwatch.correlation").joinpath("topology.yaml").read_text("utf-8")
            else:
                text = Path(path).read_text("utf-8")
            return cls.from_yaml_text(text)
        except Exception:  # noqa: BLE001
            log.exception("topology map unreadable; falling back to same-service matching only")
            return cls({})

    def distance(self, a: str, b: str, max_hops: int = 2) -> int | None:
        if a == b:
            return 0
        seen, q = {a}, deque([(a, 0)])
        while q:
            node, d = q.popleft()
            if d >= max_hops:
                continue
            for nxt in self._adj.get(node, ()):
                if nxt == b:
                    return d + 1
                if nxt not in seen:
                    seen.add(nxt)
                    q.append((nxt, d + 1))
        return None

    def related(self, svc: str | None, max_hops: int = 2) -> set[str]:
        """The service itself plus everything within `max_hops` (used to prioritise candidates)."""
        if not svc:
            return set()
        a = svc.strip().lower()
        seen, frontier = {a}, {a}
        for _ in range(max_hops):
            frontier = {n for f in frontier for n in self._adj.get(f, ())} - seen
            seen |= frontier
        return seen

    def relatedness(self, a: str | None, b: str | None) -> float:
        if not a or not b:
            return 0.0
        d = self.distance(a.strip().lower(), b.strip().lower())
        return HOP_SCORES.get(d, 0.0) if d is not None else 0.0


@lru_cache(maxsize=1)
def default_topology() -> Topology:
    return Topology.load()

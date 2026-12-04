"""Correlation strategies. Each scores one (new alert, candidate incident) pair in 0..1."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Callable, Protocol, Sequence

from .topology import Topology


@dataclass(frozen=True)
class AlertView:
    title: str
    service: str | None
    text: str
    received_at: datetime


@dataclass(frozen=True)
class Candidate:
    incident_id: int
    services: tuple[str, ...]
    texts: tuple[str, ...]
    last_alert_at: datetime
    alert_count: int
    status: str = ""


class Strategy(Protocol):
    name: str

    def score(self, alert: AlertView, cand: Candidate) -> float: ...


class TopologyStrategy:
    name = "topology"

    def __init__(self, topology: Topology):
        self.topology = topology

    def score(self, alert: AlertView, cand: Candidate) -> float:
        # An incident may have grown across several services; the closest one counts.
        return max((self.topology.relatedness(alert.service, s) for s in cand.services), default=0.0)


class TimeStrategy:
    """Linear decay: 1 at gap 0, 0 at the window. A negative gap (clock skew / backdated alert)
    or a gap at or past the window scores 0."""
    name = "time"

    def __init__(self, window_s: float):
        self.window_s = float(window_s)

    def score(self, alert: AlertView, cand: Candidate) -> float:
        gap = (alert.received_at - cand.last_alert_at).total_seconds()
        if gap < 0 or gap >= self.window_s:
            return 0.0
        return 1.0 - gap / self.window_s


# --- similarity behind an interface ---------------------------------------------------

class SimilarityBackend(Protocol):
    def similarity(self, a: str, b: str) -> float: ...


_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an the of on in at to is are was were for and or from with by this that it as be".split())


def _tokens(text: str) -> Counter:
    return Counter(t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1)


def _cosine_counts(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


class BagOfWordsSimilarity:
    """Deterministic term-frequency cosine. The default and the test backend: no network,
    no model, same answer every run."""

    def similarity(self, a: str, b: str) -> float:
        return _cosine_counts(_tokens(a), _tokens(b))


class EmbeddingSimilarity:
    """Cosine over vectors from any embedding function (`str -> Sequence[float]`), e.g. a hosted
    embedding model. Vectors are memoised so a burst of alerts embeds each text once."""

    def __init__(self, embed: Callable[[str], Sequence[float]], cache_size: int = 512):
        self._embed = lru_cache(maxsize=cache_size)(lambda t: tuple(embed(t)))

    def similarity(self, a: str, b: str) -> float:
        va, vb = self._embed(a), self._embed(b)
        dot = sum(x * y for x, y in zip(va, vb))
        na, nb = math.sqrt(sum(x * x for x in va)), math.sqrt(sum(y * y for y in vb))
        return max(0.0, dot / (na * nb)) if na and nb else 0.0


class SimilarityStrategy:
    name = "similarity"

    def __init__(self, backend: SimilarityBackend | None = None):
        self.backend = backend or BagOfWordsSimilarity()

    def score(self, alert: AlertView, cand: Candidate) -> float:
        return max((self.backend.similarity(alert.text, t) for t in cand.texts), default=0.0)

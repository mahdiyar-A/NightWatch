"""Alert -> incident correlation.

For a new alert, every open incident in the same org whose last alert is within corr_window_s is
scored by three strategies (topology, time, similarity), combined with the Settings weights. The
best candidate is merged into only if it reaches corr_threshold and is not already at
corr_group_cap. Modes: off | shadow (decide and log, merge nothing) | live.

Fail-open: correlation is an optimisation. If anything inside it raises, the alert simply becomes
its own incident (the only cost is a duplicate investigation). A single failing strategy scores 0
instead of sinking the whole decision. The work runs in a SAVEPOINT so a database error cannot
poison the caller's transaction.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import asyncpg

from .. import metrics
from ..config import Settings
from .strategies import (AlertView, Candidate, SimilarityBackend, SimilarityStrategy, Strategy, TimeStrategy,
                         TopologyStrategy)
from .topology import Topology, default_topology

if TYPE_CHECKING:  # type only: intake imports this package, so no runtime import back
    from ..intake.normalize import NormalizedAlert

log = logging.getLogger("nightwatch.correlation")

_MAX_CANDIDATES = 200         # incidents scored per alert (topologically related ones always first)
_TEXTS_PER_CANDIDATE = 10     # newest alerts of an incident that represent it
_EPS = 1e-9                   # float noise must not flip a threshold comparison


@dataclass
class CorrelationDecision:
    decision: str                       # merge | new
    reason: str                         # above_threshold | below_threshold | no_candidates | group_cap | off | error
    mode: str
    shadow: bool = False
    target: int | None = None           # incident chosen (live merge) or that would have been (shadow)
    strategy: str | None = None         # dominant strategy of the best candidate
    score: float = 0.0
    scores: dict[str, float] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    candidates: int = 0

    @property
    def merge_into(self) -> int | None:
        """The incident the caller must attach the alert to, or None to open a new one."""
        return self.target if self.decision == "merge" and not self.shadow else None

    def as_json(self) -> dict[str, Any]:
        return {"decision": self.decision, "reason": self.reason, "mode": self.mode, "shadow": self.shadow,
                "target": self.target, "strategy": self.strategy, "score": round(self.score, 4),
                "scores": {k: round(v, 4) for k, v in self.scores.items()},
                "errors": self.errors, "candidates": self.candidates}


class Correlator:
    def __init__(self, settings: Settings, *, topology: Topology | None = None,
                 similarity: SimilarityBackend | None = None,
                 strategies: list[Strategy] | None = None, weights: dict[str, float] | None = None):
        self.settings = settings
        self.topology = topology or default_topology()
        self.strategies: list[Strategy] = strategies if strategies is not None else [
            TopologyStrategy(self.topology),
            TimeStrategy(settings.corr_window_s),
            SimilarityStrategy(similarity),
        ]
        self.weights = weights if weights is not None else {
            "topology": settings.corr_w_topology, "time": settings.corr_w_time,
            "similarity": settings.corr_w_similarity}

    # -- public --------------------------------------------------------------------------
    async def correlate(self, conn: asyncpg.Connection, *, org: str, alert_id: int, alert: "NormalizedAlert",
                        received_at: datetime, mode: str | None = None) -> CorrelationDecision:
        """Decide for one stored alert and record the decision in alerts.correlation. Never raises."""
        mode = mode or self.settings.corr_mode
        try:
            async with conn.transaction():          # savepoint inside the caller's transaction
                dec = await self._decide(conn, org, alert, received_at, mode)
                await conn.execute("UPDATE alerts SET correlation=$2 WHERE id=$1", alert_id, dec.as_json())
        except Exception:  # noqa: BLE001 - fail open, see module docstring
            log.exception("correlation failed; alert becomes its own incident")
            dec = CorrelationDecision("new", "error", mode, errors=["correlator"])
            try:
                async with conn.transaction():
                    await conn.execute("UPDATE alerts SET correlation=$2 WHERE id=$1", alert_id, dec.as_json())
            except Exception:  # noqa: BLE001
                log.exception("could not record the correlation failure")
        metrics.inc("correlation_total", decision=dec.decision, reason=dec.reason, mode=dec.mode)
        if dec.shadow and dec.decision == "merge":
            metrics.inc("correlation_shadow_would_merge_total")
        return dec

    # -- internals -----------------------------------------------------------------------
    async def _decide(self, conn, org: str, alert: "NormalizedAlert", received_at: datetime,
                      mode: str) -> CorrelationDecision:
        if mode == "off":
            return CorrelationDecision("new", "off", mode)
        shadow = mode == "shadow"
        cands = await self._candidates(conn, org, received_at, alert.service)
        if not cands:
            return CorrelationDecision("new", "no_candidates", mode, shadow=shadow)

        view = AlertView(alert.title, alert.service, alert.text, received_at)
        scored: list[tuple[float, Candidate, dict[str, float], list[str]]] = []
        for c in cands:
            scores, errors = self._score(view, c)
            weighted = min(1.0, sum(self.weights.get(n, 0.0) * s for n, s in scores.items()))
            scored.append((weighted, c, scores, errors))

        key = lambda t: (t[0], t[1].last_alert_at, t[1].incident_id)  # noqa: E731 - ties: most recent, newest id
        best_any = max(scored, key=key)
        eligible = [t for t in scored if t[1].alert_count < self.settings.corr_group_cap]
        best = max(eligible, key=key) if eligible else None
        thr = self.settings.corr_threshold

        def build(t, decision: str, reason: str) -> CorrelationDecision:
            weighted, c, scores, errors = t
            contrib = {n: self.weights.get(n, 0.0) * s for n, s in scores.items()}
            dominant = max(contrib, key=contrib.get) if contrib and max(contrib.values()) > 0 else None
            all_errors = sorted({e for tt in scored for e in tt[3]})
            return CorrelationDecision(decision, reason, mode, shadow=shadow, target=c.incident_id,
                                       strategy=dominant, score=weighted, scores=scores,
                                       errors=all_errors, candidates=len(scored))

        if best is not None and best[0] >= thr - _EPS:
            return build(best, "merge", "above_threshold")
        if best_any[0] >= thr - _EPS:
            # Would have merged, but every good match is a full group: start a fresh incident
            # rather than letting one outage swallow the queue forever.
            d = build(best_any, "new", "group_cap")
            d.target = None
            return d
        d = build(best_any, "new", "below_threshold")
        d.target = None
        return d

    def _score(self, view: AlertView, cand: Candidate) -> tuple[dict[str, float], list[str]]:
        scores: dict[str, float] = {}
        errors: list[str] = []
        for strat in self.strategies:
            try:
                s = float(strat.score(view, cand))
                if math.isnan(s):
                    raise ValueError("NaN score")
                scores[strat.name] = max(0.0, min(1.0, s))
            except Exception:  # noqa: BLE001 - a broken strategy scores 0 (never breaks intake)
                log.exception("correlation strategy %s failed", getattr(strat, "name", "?"))
                metrics.inc("correlation_strategy_errors_total", strategy=getattr(strat, "name", "?"))
                scores[getattr(strat, "name", "?")] = 0.0
                errors.append(getattr(strat, "name", "?"))
        return scores, errors

    async def _candidates(self, conn, org: str, received_at: datetime, service: str | None) -> list[Candidate]:
        rows = await conn.fetch(
            """SELECT id, title, service, last_alert_at, alert_count, status FROM incidents
                WHERE org=$1 AND status NOT IN ('merged','abandoned')
                  AND abs(extract(epoch FROM ($2::timestamptz - last_alert_at))) < $3::float8
                ORDER BY (lower(coalesce(service, '')) = ANY($5::text[])) DESC, last_alert_at DESC, id DESC
                LIMIT $4""",
            org, received_at, float(self.settings.corr_window_s), _MAX_CANDIDATES,
            sorted(self.topology.related(service)))
        if not rows:
            return []
        alerts = await conn.fetch(
            """SELECT incident_id, service, title FROM (
                   SELECT incident_id, service, title,
                          row_number() OVER (PARTITION BY incident_id ORDER BY id DESC) AS rn
                     FROM alerts WHERE incident_id = ANY($1::bigint[])) t
                WHERE rn <= $2""", [r["id"] for r in rows], _TEXTS_PER_CANDIDATE)
        by_inc: dict[int, list[asyncpg.Record]] = {}
        for a in alerts:
            by_inc.setdefault(a["incident_id"], []).append(a)
        out = []
        for r in rows:
            group = by_inc.get(r["id"], [])
            services = {(a["service"] or "").lower() for a in group} | {(r["service"] or "").lower()}
            texts = [f"{a['title']} {a['service'] or ''}".strip() for a in group] or [
                f"{r['title'] or ''} {r['service'] or ''}".strip()]
            out.append(Candidate(r["id"], tuple(sorted(s for s in services if s)), tuple(texts),
                                 r["last_alert_at"], r["alert_count"], r["status"]))
        return out

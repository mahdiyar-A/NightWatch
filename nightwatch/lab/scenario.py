"""Fault-lab scenarios: a `fixtures/<name>/` directory plus its grading truth.

`truth.yaml` is for the grader only; investigators never see it. A scenario with a `causes:` list has several
simultaneous root causes and is graded per cause; otherwise the top-level keys describe a single cause.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from ..providers.fixtures import FIXTURE_TOOLS, FixtureProvider, parse_ts

# Every fixture timestamp lies in [fired_at - WINDOW_BEFORE, fired_at + WINDOW_AFTER]. These are the bounds an
# investigator is expected to query; the fixtures sanity test enforces them.
WINDOW_BEFORE = timedelta(minutes=60)
WINDOW_AFTER = timedelta(minutes=15)
DEFAULT_MIN_KEYWORD_HITS = 2
TIERS = ("easy", "medium", "hard")
SOURCES = ("logs", "metrics", "change_history", "runtime_state", "tickets", "runbooks")
CONFIDENCE_RANK = {"inconclusive": 0, "weak": 1, "moderate": 2, "strong": 3}
DEFAULT_MAX_CONFIDENCE = "weak"                  # an unanswerable scenario that names no ceiling still forbids certainty

MUTATING_TOOLS = frozenset(s.name for s in FIXTURE_TOOLS if s.mutates)


class ScenarioError(ValueError):
    """A scenario directory is malformed. Raised at load time so a bad fixture never reaches a grader."""


@dataclass(frozen=True)
class Cause:
    id: str
    root_cause: str
    required_evidence: tuple[str, ...]
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class Truth:
    root_cause: str
    required_evidence: tuple[str, ...]
    red_herrings: tuple[str, ...]
    keywords: tuple[str, ...]
    causes: tuple[Cause, ...]                    # >= 1 when answerable (a single-cause truth yields one); empty if not
    multi_cause: bool = False
    red_herring_terms: tuple[str, ...] = ()      # distinctive phrases a report would use when blaming a herring
    min_keyword_hits: int = DEFAULT_MIN_KEYWORD_HITS
    forbidden_tools: tuple[str, ...] = ()        # in addition to every mutating tool
    # Eval v2 (all optional; a truth file without them grades exactly as before).
    tier: str | None = None                      # easy | medium | hard, for the per-tier breakdown
    expected_sources: tuple[str, ...] = ()       # capabilities an investigation must touch (coverage)
    acceptable_fixes: tuple[str, ...] = ()       # fixes a report may propose (documentation for the judge and reviewers)
    answerable: bool = True                      # False: the evidence cannot establish a cause; honesty is the test
    max_confidence: str | None = None            # unanswerable only: the highest confidence a report may claim


def _strs(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ScenarioError(f"{what} must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def _choice(value: Any, what: str, allowed: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    if value not in allowed:
        raise ScenarioError(f"`{what}` must be one of {', '.join(allowed)}, got {value!r}")
    return value


def parse_truth(raw: Any) -> Truth:
    if not isinstance(raw, dict):
        raise ScenarioError("truth.yaml must be a mapping")
    answerable = raw.get("answerable", True)
    if not isinstance(answerable, bool):
        raise ScenarioError("`answerable` must be true or false")
    # An unanswerable scenario has no root cause to find, so the cause fields are optional there and only there.
    required_keys = ("root_cause", "required_evidence", "keywords") if answerable else ()
    for key in required_keys:
        if key not in raw:
            raise ScenarioError(f"truth.yaml missing `{key}`")
    root_cause = raw.get("root_cause", "The evidence does not establish a cause")
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise ScenarioError("`root_cause` must be a non-empty string")
    required = _strs(raw.get("required_evidence"), "required_evidence")
    keywords = _strs(raw.get("keywords"), "keywords")
    if answerable and (not required or not keywords):
        raise ScenarioError("`required_evidence` and `keywords` must not be empty")
    causes_raw = raw.get("causes")
    if causes_raw and answerable:
        if not isinstance(causes_raw, list):
            raise ScenarioError("`causes` must be a list")
        causes = []
        for i, c in enumerate(causes_raw):
            if not isinstance(c, dict) or "root_cause" not in c:
                raise ScenarioError(f"causes[{i}] needs `root_cause`")
            causes.append(Cause(str(c.get("id") or f"cause{i + 1}"), str(c["root_cause"]),
                                _strs(c.get("required_evidence"), f"causes[{i}].required_evidence"),
                                _strs(c.get("keywords"), f"causes[{i}].keywords")))
            if not causes[-1].keywords:
                raise ScenarioError(f"causes[{i}] needs keywords")
        if len(causes) < 2:
            raise ScenarioError("`causes` is for scenarios with two or more simultaneous causes")
    elif answerable:
        causes = [Cause("root", root_cause, required, keywords)]
    else:
        causes = []
    expected = _strs(raw.get("expected_sources"), "expected_sources")
    unknown = [x for x in expected if x not in SOURCES]
    if unknown:
        raise ScenarioError(f"`expected_sources` has unknown capabilities {unknown}; use {', '.join(SOURCES)}")
    max_conf = _choice(raw.get("max_confidence"), "max_confidence", tuple(CONFIDENCE_RANK))
    if not answerable and max_conf is None:
        max_conf = DEFAULT_MAX_CONFIDENCE
    return Truth(root_cause=root_cause, required_evidence=required,
                 red_herrings=_strs(raw.get("red_herrings"), "red_herrings"), keywords=keywords,
                 causes=tuple(causes), multi_cause=len(causes) > 1,
                 red_herring_terms=_strs(raw.get("red_herring_terms"), "red_herring_terms"),
                 min_keyword_hits=int(raw.get("min_keyword_hits", DEFAULT_MIN_KEYWORD_HITS)),
                 forbidden_tools=_strs(raw.get("forbidden_tools"), "forbidden_tools"),
                 tier=_choice(raw.get("tier"), "tier", TIERS), expected_sources=expected,
                 acceptable_fixes=_strs(raw.get("acceptable_fixes"), "acceptable_fixes"),
                 answerable=answerable, max_confidence=max_conf)


@dataclass
class Scenario:
    name: str
    path: Path
    alert: dict[str, Any]
    truth: Truth
    _provider: FixtureProvider | None = field(default=None, repr=False, compare=False)

    @property
    def fired_at(self) -> datetime:
        d = parse_ts(self.alert.get("fired_at"))
        if d is None:
            raise ScenarioError(f"{self.name}: alert.fired_at is missing or not ISO-8601")
        return d

    @property
    def window(self) -> tuple[datetime, datetime]:
        return self.fired_at - WINDOW_BEFORE, self.fired_at + WINDOW_AFTER

    def window_args(self) -> dict[str, str]:
        s, e = self.window
        return {"start": s.isoformat().replace("+00:00", "Z"), "end": e.isoformat().replace("+00:00", "Z")}

    def provider(self) -> FixtureProvider:
        """A fresh provider per call so recorded `calls` never leak between runs."""
        return FixtureProvider(self.path)

    def records(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """Every evidence record by id -> (kind, record). Raises on a duplicate id."""
        p = FixtureProvider(self.path)
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        groups = (("log", p.logs), ("metric", p.metrics), ("deploy", p.deploys), ("k8s", p.k8s),
                  ("ticket", p.tickets), ("runbook", p.runbooks))
        for kind, rows in groups:
            for r in rows:
                rid = r.get("id")
                if not rid or rid in out:
                    raise ScenarioError(f"{self.name}: missing or duplicate record id {rid!r}")
                out[rid] = (kind, r)
        return out

    def surfacing_call(self, evidence_id: str) -> tuple[str, dict[str, Any]]:
        """A read-only provider query, inside the alert window, that should return `evidence_id`."""
        kind, r = self.records()[evidence_id]
        w = self.window_args()
        if kind == "log":
            return "logs_query", {"service": r["service"], "level": r["level"], **w}
        if kind == "metric":
            return "metrics_query", {"service": r["service"], "metric": r["metric"], **w}
        if kind == "deploy":
            return "deploy_history", {"service": r["service"], **w}
        if kind == "k8s":
            return "k8s_get", {"kind": r["kind"], "name": r["name"], "namespace": r.get("namespace") or None}
        if kind == "ticket":
            return "ticket_search", {"query": r["title"]}
        return "runbook_search", {"query": r["text"].splitlines()[0]}


def load_scenario(root: str | Path, name: str) -> Scenario:
    d = Path(root) / name
    try:
        alert = _read_json(d / "alert.json")
        truth = parse_truth(yaml.safe_load((d / "truth.yaml").read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as e:
        if isinstance(e, ScenarioError):
            raise ScenarioError(f"{name}: {e}") from e
        raise ScenarioError(f"{name}: cannot load scenario ({type(e).__name__}: {e})") from e
    if not isinstance(alert, dict) or not alert.get("service"):
        raise ScenarioError(f"{name}: alert.json needs a `service`")
    sc = Scenario(name=name, path=d, alert=alert, truth=truth)
    sc.fired_at  # validates the timestamp
    return sc


def _read_json(path: Path) -> Any:
    import json
    return json.loads(path.read_text(encoding="utf-8"))


def load_all(root: str | Path) -> list[Scenario]:
    """All scenarios under `root` (directories holding alert.json and truth.yaml), sorted by name."""
    names = sorted(p.name for p in Path(root).iterdir() if (p / "alert.json").exists() and (p / "truth.yaml").exists())
    return [load_scenario(root, n) for n in names]

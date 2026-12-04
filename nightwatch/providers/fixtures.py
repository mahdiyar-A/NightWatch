"""Fixture provider: replayable JSON scenarios so demos and tests need no live cluster.

Layout of `fixtures/<scenario>/`:
    alert.json     {source, source_alert_id, title, service, severity, fired_at, payload}
    truth.yaml     {root_cause, required_evidence[], red_herrings[], keywords[]}   (lab grader only)
    logs.json      [{id, ts, service, level, message}]
    metrics.json   [{id, metric, service, points:[{ts, value}]}]
    deploys.json   [{id, service, ts, kind: deploy|config|merge, sha, author, summary, deployed}]
    k8s.json       [{id, kind, name, namespace, status:{...}}]
    tickets.json   [{id, title, body, ts, resolution}]
    runbooks/*.md  (evidence id = file stem)

Every record a tool returns carries its `id`; investigators cite those ids and the grader
checks them. Log and metric tools require a time window and return an error if it is missing.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import CallContext, ToolResult, ToolSpec

_WINDOW_PROPS = {
    "start": {"type": "string", "description": "ISO-8601 window start (required)"},
    "end": {"type": "string", "description": "ISO-8601 window end (required)"},
}


def _spec(name, desc, props, required, capability, **kw) -> ToolSpec:
    return ToolSpec(name, desc, {"type": "object", "properties": props, "required": required},
                    capability, **kw)


FIXTURE_TOOLS: list[ToolSpec] = [
    _spec("logs_query", "Search service logs inside a required time window.",
          {"service": {"type": "string"}, "query": {"type": "string"},
           "level": {"type": "string", "description": "debug|info|warn|error"}, **_WINDOW_PROPS},
          ["service", "start", "end"], "logs"),
    _spec("metrics_query", "Fetch metric series for a service inside a required time window.",
          {"service": {"type": "string"}, "metric": {"type": "string"}, **_WINDOW_PROPS},
          ["service", "start", "end"], "metrics"),
    _spec("deploy_history", "List deployments, config changes and merges for a service in a window.",
          {"service": {"type": "string"}, **_WINDOW_PROPS}, ["service", "start", "end"], "change_history"),
    _spec("k8s_get", "Read current Kubernetes object state (read-only).",
          {"kind": {"type": "string"}, "name": {"type": "string"}, "namespace": {"type": "string"}},
          ["kind"], "runtime_state"),
    _spec("ticket_search", "Search past incident tickets by keyword.",
          {"query": {"type": "string"}}, ["query"], "tickets"),
    _spec("runbook_search", "Search runbooks by keyword.",
          {"query": {"type": "string"}}, ["query"], "runbooks"),
    # A mutating tool exists on purpose: it proves investigators can never reach it.
    _spec("restart_service", "Restart a service (mutating; effect executor only).",
          {"service": {"type": "string"}}, ["service"], "remediation",
          category="remediation", mutates=True, cacheable=False, idempotent=False),
]


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        d = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _load(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _out(results: list[Any], **extra: Any) -> ToolResult:
    return ToolResult(json.dumps({"count": len(results), "results": results, **extra}, default=str))


def _err(msg: str) -> ToolResult:
    return ToolResult(json.dumps({"success": False, "error": msg}), is_error=True)


class FixtureProvider:
    name = "fixtures"

    def __init__(self, scenario_dir: str | Path):
        self.dir = Path(scenario_dir)
        self.tools = list(FIXTURE_TOOLS)
        self.logs = _load(self.dir / "logs.json", [])
        self.metrics = _load(self.dir / "metrics.json", [])
        self.deploys = _load(self.dir / "deploys.json", [])
        self.k8s = _load(self.dir / "k8s.json", [])
        self.tickets = _load(self.dir / "tickets.json", [])
        rb = self.dir / "runbooks"
        self.runbooks = ([{"id": p.stem, "text": p.read_text(encoding="utf-8")} for p in sorted(rb.glob("*.md"))]
                         if rb.exists() else [])
        self.calls: list[tuple[str, dict[str, Any]]] = []     # test visibility

    @classmethod
    def for_scenario(cls, fixtures_root: str | Path, name: str) -> "FixtureProvider":
        return cls(Path(fixtures_root) / name)

    async def call(self, tool: str, args: dict[str, Any], ctx: CallContext) -> ToolResult:
        self.calls.append((tool, dict(args)))
        fn = getattr(self, f"_t_{tool}", None)
        if fn is None:
            return _err(f"unknown tool {tool!r}")
        try:
            return fn(args)
        except Exception as e:  # a tool bug becomes an error result, never an exception into the agent loop
            return _err(f"{type(e).__name__}: {e}")

    # --- helpers ---
    @staticmethod
    def _window(args: dict[str, Any]):
        s, e = parse_ts(args.get("start")), parse_ts(args.get("end"))
        if s is None or e is None:
            return None, None, "time window required: pass ISO-8601 `start` and `end`"
        if e < s:
            return None, None, "`end` is before `start`"
        return s, e, None

    @staticmethod
    def _in(ts: Any, s: datetime, e: datetime) -> bool:
        d = parse_ts(ts)
        return d is not None and s <= d <= e

    # --- tools ---
    def _t_logs_query(self, a):
        s, e, err = self._window(a)
        if err:
            return _err(err)
        q = (a.get("query") or "").lower()
        lvl = (a.get("level") or "").lower()
        rows = [r for r in self.logs if r.get("service") == a.get("service") and self._in(r.get("ts"), s, e)
                and (not q or q in str(r.get("message", "")).lower())
                and (not lvl or str(r.get("level", "")).lower() == lvl)]
        return _out(rows[:200], truncated=len(rows) > 200)

    def _t_metrics_query(self, a):
        s, e, err = self._window(a)
        if err:
            return _err(err)
        rows = []
        for m in self.metrics:
            if m.get("service") != a.get("service"):
                continue
            if a.get("metric") and a["metric"] not in m.get("metric", ""):
                continue
            pts = [p for p in m.get("points", []) if self._in(p.get("ts"), s, e)]
            if pts:
                rows.append({"id": m["id"], "metric": m["metric"], "service": m["service"], "points": pts})
        return _out(rows)

    def _t_deploy_history(self, a):
        s, e, err = self._window(a)
        if err:
            return _err(err)
        rows = [d for d in self.deploys if d.get("service") == a.get("service") and self._in(d.get("ts"), s, e)]
        return _out(rows)

    def _t_k8s_get(self, a):
        rows = [o for o in self.k8s if o.get("kind", "").lower() == str(a.get("kind", "")).lower()
                and (not a.get("name") or o.get("name") == a["name"])
                and (not a.get("namespace") or o.get("namespace") == a["namespace"])]
        return _out(rows)

    def _search(self, items, q, text_of):
        terms = [t for t in (q or "").lower().split() if t]
        scored = []
        for it in items:
            blob = text_of(it).lower()
            score = sum(blob.count(t) for t in terms)
            if score:
                scored.append((score, it))
        scored.sort(key=lambda x: -x[0])
        return [it for _, it in scored[:10]]

    def _t_ticket_search(self, a):
        return _out(self._search(self.tickets, a.get("query"), lambda t: f"{t.get('title','')} {t.get('body','')} {t.get('resolution','')}"))

    def _t_runbook_search(self, a):
        return _out(self._search(self.runbooks, a.get("query"), lambda r: r["text"]))

    def _t_restart_service(self, a):  # reachable only via the effect executor
        return ToolResult(json.dumps({"success": True, "restarted": a.get("service")}))

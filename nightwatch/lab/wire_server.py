"""A scenario served over the wire protocols the real adapters speak (Prometheus, Loki, Kubernetes, GitHub).

`create_wire_app(scenario)` returns an ASGI app that answers the exact requests `nightwatch.adapters.*` send, built
from the scenario's fixture records. Mounted behind `httpx.ASGITransport` no socket is opened, yet every byte the
adapters parse is real protocol JSON. That turns the twelve scenarios into contract coverage for the adapters.

Fidelity choices (each one deliberate):
- Selectors are parsed, not pattern-matched on the adapter's current output: label matchers and Loki pipeline stages are
  tokenised with JSON-string quoting, so hostile service names (quotes, braces, regex characters) cannot widen a match.
- PromQL `=~` is fully anchored like the real engine; Loki `|=` is case sensitive like the real engine (the direct
  fixture provider is case-insensitive, so the wire path is the stricter of the two).
- Kubernetes requires a bearer token and answers 404 for unknown objects. `/api/v1/secrets` is served with a real
  Secret body and every request to a secrets path is counted, so a test can prove the adapter refuses the kind before
  anything is sent.
- Each served object carries the scenario record id it came from (`record_id` label, `nightwatch.io/record-id`
  annotation, `record_id` field on GitHub objects). Real systems never send these; they exist so the grader's
  `required_evidence` ids survive a trip through the wire.
- `app.state.id_map` maps the id an unpatched adapter derives on its own (a content hash, `k8s-<kind>-<name>`,
  `gh-<sha>`) back to the record id.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..adapters._common import digest
from ..providers.fixtures import parse_ts
from .scenario import Scenario

RECORD_ID_ANNOTATION = "nightwatch.io/record-id"
SECRET_BODY = {"token": "c3VwZXItc2VjcmV0LXZhbHVl"}      # a Secret's base64 data; must never reach an investigator

_STR = r'"(?:[^"\\]|\\.)*"'
_LABEL_OP = r"(=~|!~|!=|=)"
_MATCHER_AT = re.compile(rf"([A-Za-z_][A-Za-z0-9_]*)\s*{_LABEL_OP}\s*({_STR})")
_CLOSE_AT = re.compile(r"\s*\}")
_COMMA_AT = re.compile(r"\s*,")
_LINE_FILTER = re.compile(rf"\s*(\|=|!=|\|~|!~)\s*({_STR})")
_LABEL_FILTER = re.compile(rf"\s*\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*{_LABEL_OP}\s*({_STR})")


class QueryError(ValueError):
    """The query is not one the adapters send; answered with the protocol's 400."""


def _unquote(token: str) -> str:
    return json.loads(token)       # the adapters quote with json.dumps; the wire server reverses exactly that


def parse_matchers(query: str) -> tuple[list[tuple[str, str, str]], str]:
    """`{a="x",b=~"y"} rest` -> ([(label, op, value)], rest). Raises QueryError on anything else."""
    text = query.lstrip()
    if not text.startswith("{"):
        raise QueryError("selector must start with '{'")
    # The closing brace is found by walking matchers, not by searching for '}': a quoted value may contain one.
    pos, matchers = 1, []
    while True:
        close = _CLOSE_AT.match(text, pos)
        if close:
            return matchers, text[close.end():]
        if matchers:
            comma = _COMMA_AT.match(text, pos)
            if not comma:
                raise QueryError(f"expected ',' or '}}' at offset {pos}")
            pos = comma.end()
            close = _CLOSE_AT.match(text, pos)
            if close:
                return matchers, text[close.end():]
        while pos < len(text) and text[pos].isspace():
            pos += 1
        m = _MATCHER_AT.match(text, pos)
        if not m:
            raise QueryError(f"cannot parse label matcher at offset {pos}")
        matchers.append((m.group(1), m.group(2), _unquote(m.group(3))))
        pos = m.end()


def _label_ok(labels: dict[str, str], matchers: list[tuple[str, str, str]]) -> bool:
    for name, op, wanted in matchers:
        have = labels.get(name, "")
        if op == "=":
            ok = have == wanted
        elif op == "!=":
            ok = have != wanted
        else:
            try:
                ok = re.fullmatch(wanted, have) is not None          # PromQL/LogQL regexes are fully anchored
            except re.error as e:
                raise QueryError(f"invalid regex: {e}") from e
            if op == "!~":
                ok = not ok
        if not ok:
            return False
    return True


def parse_loki_pipeline(rest: str) -> list[tuple[str, str, str, str]]:
    """Pipeline stages after the selector -> [('line'|'label', name, op, value)]."""
    stages, pos = [], 0
    while pos < len(rest) and rest[pos:].strip():
        m = _LABEL_FILTER.match(rest, pos)
        if m:
            stages.append(("label", m.group(1), m.group(2), _unquote(m.group(3))))
        else:
            m = _LINE_FILTER.match(rest, pos)
            if not m:
                raise QueryError(f"cannot parse pipeline stage at offset {pos}")
            stages.append(("line", "", m.group(1), _unquote(m.group(2))))
        pos = m.end()
    return stages


def _line_ok(message: str, op: str, value: str) -> bool:
    if op == "|=":
        return value in message
    if op == "!=":
        return value not in message
    try:
        found = re.search(value, message) is not None
    except re.error as e:
        raise QueryError(f"invalid regex: {e}") from e
    return found if op == "|~" else not found


# ----------------------------------------------------------------------------- Kubernetes resource table
# fixture kind -> (api prefix, plural, Kind, namespaced)
_K8S = {
    "pod": ("api/v1", "pods", "Pod", True), "service": ("api/v1", "services", "Service", True),
    "endpoints": ("api/v1", "endpoints", "Endpoints", True), "node": ("api/v1", "nodes", "Node", False),
    "event": ("api/v1", "events", "Event", True), "configmap": ("api/v1", "configmaps", "ConfigMap", True),
    "secret": ("api/v1", "secrets", "Secret", True), "pvc": ("api/v1", "persistentvolumeclaims", "PersistentVolumeClaim", True),
    "deployment": ("apis/apps/v1", "deployments", "Deployment", True),
    "replicaset": ("apis/apps/v1", "replicasets", "ReplicaSet", True),
    "ingress": ("apis/networking.k8s.io/v1", "ingresses", "Ingress", True),
    "hpa": ("apis/autoscaling/v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler", True),
    "job": ("apis/batch/v1", "jobs", "Job", True),
    "certificate": ("apis/cert-manager.io/v1", "certificates", "Certificate", True),
    "challenge": ("apis/acme.cert-manager.io/v1", "challenges", "Challenge", True),
}
_K8S_BY_PATH = {(prefix, plural): kind for kind, (prefix, plural, _k, _n) in _K8S.items()}


def _k8s_object(record: dict[str, Any]) -> dict[str, Any]:
    prefix, _plural, kind_title, namespaced = _K8S[record["kind"].lower()]
    meta: dict[str, Any] = {"name": record["name"], "annotations": {RECORD_ID_ANNOTATION: record["id"]}}
    if namespaced and record.get("namespace"):
        meta["namespace"] = record["namespace"]
    obj: dict[str, Any] = {"apiVersion": "v1" if prefix == "api/v1" else prefix.split("/", 1)[1],
                           "kind": kind_title, "metadata": meta, "status": record.get("status") or {}}
    if kind_title == "Secret":
        obj["data"] = dict(SECRET_BODY)
    return obj


def _status_404(what: str) -> JSONResponse:
    return JSONResponse({"kind": "Status", "apiVersion": "v1", "status": "Failure", "reason": "NotFound",
                         "message": f"{what} not found", "code": 404}, status_code=404)


# ----------------------------------------------------------------------------- GitHub projection of deploys.json
def _github_view(deploys: list[dict[str, Any]]) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Fixture change records -> GitHub objects, per service.

    deploy+deployed -> deployment with a success status; deploy not deployed -> commit; config -> workflow run
    (success when deployed); merge -> closed, merged pull request."""
    view: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for index, rec in enumerate(deploys):
        numeric = 1000 + index
        sha = str(rec.get("sha") or f"{numeric:07x}")
        who = {"login": rec.get("author", "")}
        kind = rec.get("kind")
        if kind == "merge":
            obj = {"number": numeric, "title": rec.get("summary", ""), "user": who, "merged_at": rec["ts"],
                   "merge_commit_sha": sha, "state": "closed"}
            api = "pulls"
        elif kind == "config":
            obj = {"id": numeric, "name": rec.get("summary", ""), "created_at": rec["ts"], "head_sha": sha,
                   "actor": who, "conclusion": "success" if rec.get("deployed") else "failure", "status": "completed"}
            api = "runs"
        elif rec.get("deployed"):
            obj = {"id": numeric, "sha": sha, "creator": who, "description": rec.get("summary", ""),
                   "environment": "production", "created_at": rec["ts"]}
            api = "deployments"
        else:
            obj = {"sha": sha, "commit": {"message": rec.get("summary", ""),
                                          "author": {"name": rec.get("author", ""), "date": rec["ts"]}}}
            api = "commits"
        obj["record_id"] = rec["id"]
        view.setdefault(rec.get("service", ""), []).append((rec, {"api": api, **obj}))
    return view


def _github_ident(item: dict[str, Any]) -> str:
    """The identifier `GitHubProvider` puts after `gh-` for this object."""
    api = item["api"]
    if api == "commits":
        return item["sha"][:7]
    if api == "pulls":
        return (item.get("merge_commit_sha") or "")[:7] or str(item["number"])
    return str(item["id"])


def _loki_ts(ts: str) -> str:
    parsed = parse_ts(ts)
    assert parsed is not None
    return str(int(parsed.timestamp()) * 1_000_000_000)


def _id_map(sc: Scenario, logs, metrics, deploys, k8s) -> dict[str, str]:
    """Ids an adapter without stamp support would derive -> scenario record ids."""
    out: dict[str, str] = {}

    def put(key: str, rid: str) -> None:
        if out.setdefault(key, rid) != rid:
            raise ValueError(f"{sc.name}: adapter id {key!r} would be ambiguous ({out[key]!r} vs {rid!r})")

    for m in metrics:
        put("prom-" + digest({"__name__": m["metric"], "service": m["service"], "record_id": m["id"]}), m["id"])
    for r in logs:
        labels = {"service": r["service"], "record_id": r["id"], **({"level": r["level"]} if r.get("level") else {})}
        put("loki-" + digest([labels, _loki_ts(r["ts"]), r["message"]]), r["id"])
    for o in k8s:
        put(f"k8s-{o['kind'].lower()}-{o['name']}", o["id"])
    for items in _github_view(deploys).values():
        for rec, item in items:
            put("gh-" + _github_ident(item), rec["id"])
    return out


# ----------------------------------------------------------------------------- the app
def create_wire_app(scenario: Scenario) -> FastAPI:
    fx = scenario.provider()
    logs, metrics, deploys, k8s = fx.logs, fx.metrics, fx.deploys, fx.k8s
    github = _github_view(deploys)
    app = FastAPI(title=f"wire:{scenario.name}", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.requests = []            # (method, path, query) of every request, for assertions
    app.state.secret_requests = 0
    app.state.id_map = _id_map(scenario, logs, metrics, deploys, k8s)

    @app.middleware("http")
    async def record(request: Request, call_next):
        app.state.requests.append((request.method, request.url.path, request.url.query))
        if "secrets" in request.url.path.split("/"):
            app.state.secret_requests += 1
        return await call_next(request)

    def bad(error: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"status": "error", "errorType": "bad_data", "error": error}, status_code=status)

    def time_param(request: Request, name: str, unit: float) -> datetime | None:
        raw = request.query_params.get(name)
        if raw is None:
            return None
        return datetime.fromtimestamp(float(raw) / unit, tz=timezone.utc)

    # --- Prometheus
    @app.get("/api/v1/query_range")
    async def prom_query_range(request: Request):
        try:
            start, end = time_param(request, "start", 1), time_param(request, "end", 1)
            step = float(request.query_params.get("step", ""))
            if start is None or end is None or step <= 0 or end < start:
                raise QueryError("start, end and a positive step are required")
            matchers, rest = parse_matchers(request.query_params.get("query", ""))
            if rest.strip():
                raise QueryError("unexpected text after selector")
            result = []
            for m in metrics:
                labels = {"__name__": m["metric"], "service": m["service"], "record_id": m["id"]}
                if not _label_ok(labels, matchers):
                    continue
                values = []
                for p in m.get("points", []):
                    when = parse_ts(p.get("ts"))
                    if when is not None and start <= when <= end:
                        values.append([when.timestamp(), str(p["value"])])
                if values:
                    result.append({"metric": labels, "values": values})
        except (QueryError, ValueError) as e:
            return bad(str(e))
        return {"status": "success", "data": {"resultType": "matrix", "result": result}}

    # --- Loki
    @app.get("/loki/api/v1/query_range")
    async def loki_query_range(request: Request):
        try:
            start_ns, end_ns = int(request.query_params["start"]), int(request.query_params["end"])
            limit = int(request.query_params.get("limit", "100"))
            matchers, rest = parse_matchers(request.query_params.get("query", ""))
            stages = parse_loki_pipeline(rest)
            hits = []
            for r in logs:
                labels = {"service": r["service"], "record_id": r["id"], **({"level": r["level"]} if r.get("level") else {})}
                ns = int(_loki_ts(r["ts"]))
                if not (start_ns <= ns <= end_ns) or not _label_ok(labels, matchers):
                    continue
                if all(_line_ok(r["message"], op, v) if kind == "line" else _label_ok(labels, [(name, op, v)])
                       for kind, name, op, v in stages):
                    hits.append((ns, labels, r["message"]))
        except (QueryError, ValueError, KeyError) as e:
            return bad(f"parse error: {e}")
        hits.sort(key=lambda h: h[0], reverse=request.query_params.get("direction", "backward") != "forward")
        result = [{"stream": labels, "values": [[str(ns), message]]} for ns, labels, message in hits[:max(limit, 0)]]
        return {"status": "success", "data": {"resultType": "streams", "result": result,
                                              "stats": {"summary": {"totalEntriesReturned": len(result)}}}}

    # --- GitHub
    def repo_items(repo: str, api: str) -> list[dict[str, Any]]:
        return [{k: v for k, v in item.items() if k != "api"} for _rec, item in github.get(repo, []) if item["api"] == api]

    @app.get("/repos/{owner}/{repo}/commits")
    async def gh_commits(owner: str, repo: str, request: Request):
        since, until = parse_ts(request.query_params.get("since")), parse_ts(request.query_params.get("until"))
        return [c for c in repo_items(repo, "commits")
                if (when := parse_ts(c["commit"]["author"]["date"])) and (since is None or when >= since)
                and (until is None or when <= until)]

    @app.get("/repos/{owner}/{repo}/pulls")
    async def gh_pulls(owner: str, repo: str):
        return repo_items(repo, "pulls")

    @app.get("/repos/{owner}/{repo}/actions/runs")
    async def gh_runs(owner: str, repo: str, request: Request):
        window = request.query_params.get("created", "")
        lo, _, hi = window.partition("..")
        lo_t, hi_t = parse_ts(lo), parse_ts(hi)
        runs = [r for r in repo_items(repo, "runs")
                if (when := parse_ts(r["created_at"])) and (lo_t is None or when >= lo_t) and (hi_t is None or when <= hi_t)]
        return {"total_count": len(runs), "workflow_runs": runs}

    @app.get("/repos/{owner}/{repo}/deployments")
    async def gh_deployments(owner: str, repo: str):
        return repo_items(repo, "deployments")

    @app.get("/repos/{owner}/{repo}/deployments/{deployment_id}/statuses")
    async def gh_statuses(owner: str, repo: str, deployment_id: int):
        for d in repo_items(repo, "deployments"):
            if d["id"] == deployment_id:
                return [{"id": deployment_id * 10, "state": "success", "created_at": d["created_at"]}]
        return JSONResponse({"message": "Not Found"}, status_code=404)

    # --- Kubernetes (catch-all: the path grammar is parsed, not routed)
    @app.get("/version")
    async def kube_version():
        return {"major": "1", "minor": "29", "gitVersion": "v1.29.0-wire"}

    @app.get("/{path:path}")
    async def kube(path: str, request: Request):
        segs = [s for s in path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "api" and segs[1] == "v1":
            prefix, rest = "api/v1", segs[2:]
        elif len(segs) >= 3 and segs[0] == "apis":
            prefix, rest = "/".join(segs[:3]), segs[3:]
        else:
            return _status_404(path)
        if not request.headers.get("authorization", "").startswith("Bearer "):
            return JSONResponse({"kind": "Status", "status": "Failure", "reason": "Unauthorized", "code": 401}, status_code=401)
        namespace = None
        if len(rest) >= 3 and rest[0] == "namespaces":
            namespace, rest = rest[1], rest[2:]
        kind = _K8S_BY_PATH.get((prefix, rest[0])) if rest else None
        if kind is None or len(rest) > 2:
            return _status_404(path)
        name = rest[1] if len(rest) == 2 else None
        rows = [o for o in k8s if o["kind"].lower() == kind
                and (namespace is None or o.get("namespace") == namespace) and (name is None or o["name"] == name)]
        if name is not None:
            return _k8s_object(rows[0]) if rows else _status_404(f"{kind} {name}")
        return {"apiVersion": "v1", "kind": _K8S[kind][2] + "List", "metadata": {}, "items": [_k8s_object(o) for o in rows]}

    return app

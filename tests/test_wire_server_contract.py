"""The wire server speaks the protocol shapes the adapters parse, and its selector parsing cannot be widened by
hostile service names. No database: the server is an ASGI app over fixture JSON."""
from __future__ import annotations

import json
import shutil
from datetime import datetime

import httpx
import pytest

from nightwatch.adapters._common import quote
from nightwatch.lab import load_scenario
from nightwatch.lab.wire_server import (QueryError, RECORD_ID_ANNOTATION, create_wire_app, parse_loki_pipeline,
                                        parse_matchers)

START, END = "2026-03-02T13:00:00+00:00", "2026-03-02T14:20:00+00:00"


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _ns(iso: str) -> str:
    return str(int(_ts(iso)) * 1_000_000_000)


def client_for(scenario):
    app = create_wire_app(scenario)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://wire"), app


@pytest.fixture
def oom(fixtures_dir):
    return load_scenario(fixtures_dir, "oom_killed")


async def prom(c, query):
    return await c.get("/api/v1/query_range", params={"query": query, "start": _ts(START), "end": _ts(END), "step": 30})


async def loki(c, query, **extra):
    return await c.get("/loki/api/v1/query_range",
                       params={"query": query, "start": _ns(START), "end": _ns(END), "limit": 200, **extra})


# ----------------------------------------------------------------------------- selector parsing
def test_parse_matchers_handles_braces_commas_and_escapes_inside_quoted_values():
    matchers, rest = parse_matchers('{service="a\\"}, b", __name__=~".*x\\\\.y.*",} |= "t"')
    assert matchers == [("service", "=", 'a"}, b'), ("__name__", "=~", ".*x\\.y.*")]
    assert rest.strip() == '|= "t"'


@pytest.mark.parametrize("bad", ["", "service=\"x\"", '{service="x"', '{service=x}', '{service="x" level="y"}', '{="x"}'])
def test_parse_matchers_rejects_malformed_selectors(bad):
    with pytest.raises(QueryError):
        parse_matchers(bad)


def test_loki_pipeline_stages():
    stages = parse_loki_pipeline(' |= "oom" != "probe" | level = "error" |~ "a.b"')
    assert stages == [("line", "", "|=", "oom"), ("line", "", "!=", "probe"), ("label", "level", "=", "error"),
                      ("line", "", "|~", "a.b")]
    with pytest.raises(QueryError):
        parse_loki_pipeline(" | drop everything")


# ----------------------------------------------------------------------------- Prometheus
async def test_prometheus_matrix_response_shape(oom):
    c, _ = client_for(oom)
    async with c:
        body = (await prom(c, '{service="checkout-api"}')).json()
    assert body["status"] == "success" and body["data"]["resultType"] == "matrix"
    [series] = body["data"]["result"]
    assert series["metric"] == {"__name__": "container_memory_working_set_bytes", "service": "checkout-api",
                                "record_id": "metric-mem-001"}
    assert series["values"] and all(isinstance(t, float) and isinstance(v, str) for t, v in series["values"])


async def test_prometheus_metric_regex_is_anchored_and_window_applies(oom):
    c, _ = client_for(oom)
    async with c:
        hit = (await prom(c, '{service="payments-gw",__name__=~".*goroutines.*"}')).json()["data"]["result"]
        part = (await prom(c, '{service="payments-gw",__name__=~"goroutines"}')).json()["data"]["result"]
        narrow = (await c.get("/api/v1/query_range", params={"query": '{service="checkout-api"}', "step": 30,
                                                             "start": _ts(START) - 7200, "end": _ts(START) - 3600})).json()
    assert [s["metric"]["__name__"] for s in hit] == ["go_goroutines"]
    assert part == []                                  # =~ must match the whole name, like the real engine
    assert narrow["data"]["result"] == []


@pytest.mark.parametrize("params", [{}, {"query": "up", "start": 1, "end": 2, "step": 1},
                                    {"query": '{service="x"}', "start": 5, "end": 1, "step": 1},
                                    {"query": '{service="x"}', "start": 1, "end": 2, "step": 0}])
async def test_prometheus_bad_requests_get_the_protocol_error(oom, params):
    c, _ = client_for(oom)
    async with c:
        r = await c.get("/api/v1/query_range", params=params)
    assert r.status_code == 400 and r.json()["status"] == "error" and r.json()["errorType"] == "bad_data"


HOSTILE = ['a"b', 'x}y', 'p|q', '.*', "a\\b", "it's", "ü ", 'checkout-api"} or {service=~".*', "checkout-api\n",
           "(?i)checkout-api", "checkout-api|payments-gw"]


@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_service_names_never_widen_a_prometheus_match(oom, name):
    c, _ = client_for(oom)
    async with c:
        r = await prom(c, "{service=%s}" % quote(name))
    assert r.status_code == 200 and r.json()["data"]["result"] == []


@pytest.mark.parametrize("name", HOSTILE)
async def test_hostile_service_names_never_widen_a_loki_match(oom, name):
    c, _ = client_for(oom)
    async with c:
        r = await loki(c, "{service=%s}" % quote(name))
    assert r.status_code == 200 and r.json()["data"]["result"] == []


async def test_a_hostile_service_name_is_matched_exactly_when_it_really_exists(fixtures_dir, tmp_path):
    name = 'odd"} or {service=~".*'
    root = tmp_path / "root"
    shutil.copytree(fixtures_dir / "oom_killed", root / "oom_killed")
    metrics = json.loads((root / "oom_killed" / "metrics.json").read_text(encoding="utf-8"))
    metrics[1]["service"] = name
    (root / "oom_killed" / "metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
    c, _ = client_for(load_scenario(root, "oom_killed"))
    async with c:
        exact = (await prom(c, "{service=%s}" % quote(name))).json()["data"]["result"]
        prefix = (await prom(c, '{service="odd"}')).json()["data"]["result"]
    assert [s["metric"]["record_id"] for s in exact] == [metrics[1]["id"]] and prefix == []


# ----------------------------------------------------------------------------- Loki
async def test_loki_streams_response_shape_and_filters(oom):
    c, _ = client_for(oom)
    async with c:
        body = (await loki(c, '{service="checkout-api"}')).json()
        errors = (await loki(c, '{service="checkout-api"} | level = "error"')).json()["data"]["result"]
        text = (await loki(c, '{service="checkout-api"} |= "OOMKilled"')).json()["data"]["result"]
        wrong_case = (await loki(c, '{service="checkout-api"} |= "oomkilled"')).json()["data"]["result"]
    assert body["status"] == "success" and body["data"]["resultType"] == "streams"
    for stream in body["data"]["result"]:
        assert stream["stream"]["service"] == "checkout-api" and stream["stream"]["record_id"].startswith("log-")
        [(ts, message)] = stream["values"]
        assert ts.isdigit() and len(ts) == 19 and isinstance(message, str)
    assert errors and all(s["stream"]["level"] == "error" for s in errors)
    assert {s["stream"]["record_id"] for s in errors} <= {s["stream"]["record_id"] for s in body["data"]["result"]}
    assert text and all("OOMKilled" in s["values"][0][1] for s in text)
    assert wrong_case == []                            # Loki line filters are case sensitive


async def test_loki_limit_direction_and_hostile_text_filter(oom):
    c, _ = client_for(oom)
    async with c:
        back = (await loki(c, '{service="payments-gw"}', limit=2)).json()["data"]["result"]
        fwd = (await loki(c, '{service="payments-gw"}', limit=2, direction="forward")).json()["data"]["result"]
        hostile = await loki(c, '{service="checkout-api"} |= %s' % quote('a"} | drop'))
        broken = await c.get("/loki/api/v1/query_range", params={"query": "{service=", "start": "1", "end": "2"})
    assert len(back) == len(fwd) == 2
    assert int(back[0]["values"][0][0]) >= int(back[1]["values"][0][0]) and int(fwd[0]["values"][0][0]) <= int(fwd[1]["values"][0][0])
    assert hostile.status_code == 200 and hostile.json()["data"]["result"] == []
    assert broken.status_code == 400


# ----------------------------------------------------------------------------- Kubernetes
AUTH = {"Authorization": "Bearer t"}


async def test_kubernetes_list_get_and_stamped_annotation(oom):
    c, _ = client_for(oom)
    async with c:
        listing = (await c.get("/api/v1/namespaces/prod/pods", headers=AUTH)).json()
        one = (await c.get("/api/v1/namespaces/prod/pods/checkout-api-7d9f8b-xk2lp", headers=AUTH)).json()
        cluster = (await c.get("/api/v1/pods", headers=AUTH)).json()
        other_ns = (await c.get("/api/v1/namespaces/staging/pods", headers=AUTH)).json()
    assert listing["kind"] == "PodList" and len(listing["items"]) == 4 == len(cluster["items"]) and other_ns["items"] == []
    assert one["kind"] == "Pod" and one["metadata"]["namespace"] == "prod"
    assert one["metadata"]["annotations"][RECORD_ID_ANNOTATION] == "k8s-001" and "status" in one


async def test_kubernetes_requires_a_bearer_token_and_404s_unknowns(oom):
    c, _ = client_for(oom)
    async with c:
        assert (await c.get("/api/v1/namespaces/prod/pods")).status_code == 401
        missing = await c.get("/api/v1/namespaces/prod/pods/nope", headers=AUTH)
        weird = await c.get("/api/v1/namespaces/prod/widgets", headers=AUTH)
        version = await c.get("/version")
    assert missing.status_code == 404 and missing.json()["kind"] == "Status" and missing.json()["reason"] == "NotFound"
    assert weird.status_code == 404 and version.status_code == 200


async def test_kubernetes_group_paths_and_cluster_scoped_nodes(fixtures_dir):
    cpu = create_wire_app(load_scenario(fixtures_dir, "cpu_throttling"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=cpu), base_url="http://wire") as c:
        empty = (await c.get("/apis/apps/v1/namespaces/prod/deployments", headers=AUTH)).json()
        node = (await c.get("/api/v1/nodes/worker-7", headers=AUTH)).json()
    bad = create_wire_app(load_scenario(fixtures_dir, "bad_deploy"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bad), base_url="http://wire") as c:
        dep = (await c.get("/apis/apps/v1/namespaces/prod/deployments", headers=AUTH)).json()
    assert empty["items"] == []
    assert dep["kind"] == "DeploymentList" and dep["items"] and dep["items"][0]["apiVersion"] == "apps/v1"
    assert node["kind"] == "Node" and "namespace" not in node["metadata"]


# ----------------------------------------------------------------------------- GitHub
async def test_github_projects_change_records_into_github_shapes(fixtures_dir):
    sc = load_scenario(fixtures_dir, "bad_deploy")
    c, app = client_for(sc)
    async with c:
        deployments = (await c.get("/repos/wire/pricing-api/deployments")).json()
        statuses = (await c.get(f"/repos/wire/pricing-api/deployments/{deployments[0]['id']}/statuses")).json()
        pulls = (await c.get("/repos/wire/pricing-api/pulls")).json()
        runs = (await c.get("/repos/wire/pricing-api/actions/runs", params={"created": f"{START}..{END}"})).json()
        commits = (await c.get("/repos/wire/pricing-api/commits", params={"since": START, "until": END})).json()
        other = (await c.get("/repos/wire/cart-api/deployments")).json()
    assert [d["record_id"] for d in deployments] == ["deploy-002"] and deployments[0]["sha"] == "9f3e21c"
    assert statuses[0]["state"] == "success" and statuses[0]["created_at"] == "2026-03-12T11:02:00Z"
    assert [p["record_id"] for p in pulls] == ["deploy-001"] and pulls[0]["merged_at"] and pulls[0]["merge_commit_sha"] == "c4d88e1"
    assert runs == {"total_count": 0, "workflow_runs": []} and commits == []
    assert [d["record_id"] for d in other] == ["deploy-003"]
    assert app.state.id_map["gh-c4d88e1"] == "deploy-001" and app.state.id_map["gh-1002"] == "deploy-002"


@pytest.mark.parametrize("name", sorted(p.name for p in __import__("pathlib").Path(__file__).resolve().parents[1].glob("fixtures/*") if (p / "truth.yaml").exists()))
def test_every_scenario_builds_an_app_with_an_unambiguous_id_map(fixtures_dir, name):
    sc = load_scenario(fixtures_dir, name)
    app = create_wire_app(sc)                          # raises if two records would collapse to one adapter id
    fx = sc.provider()
    assert len(app.state.id_map) == len(fx.logs) + len(fx.metrics) + len(fx.k8s) + len(fx.deploys)

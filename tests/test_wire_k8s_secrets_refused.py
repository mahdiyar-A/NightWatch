"""Secrets are refused by the adapter before any request is made. The wire server serves a real Secret body at
`/api/v1/secrets`, so a zero request count proves the refusal is the adapter's, not the server's."""
from __future__ import annotations

import json

import httpx
import pytest

from nightwatch.lab import load_scenario
from nightwatch.lab.wire import build_wire_registry
from nightwatch.lab.wire_server import SECRET_BODY
from nightwatch.providers.base import CallContext

CTX = CallContext(run_id=1, incident_id=1, agent_id="a", role="generalist")


@pytest.mark.parametrize("scenario", ["expired_certificate", "image_pull_backoff"])    # both fixtures hold secret records
@pytest.mark.parametrize("args", [{"kind": "secret"}, {"kind": "Secret", "namespace": "prod"},
                                  {"kind": "secret", "namespace": "prod", "name": "regcred"}])
async def test_adapter_refuses_secret_reads_without_sending_a_request(fixtures_dir, scenario, args):
    registry, app = build_wire_registry(load_scenario(fixtures_dir, scenario))
    result = await registry.provider_for("k8s_get").call("k8s_get", args, CTX)
    assert result.is_error and result.refused
    assert json.loads(result.content)["error"] == "kind is not permitted"
    assert app.state.secret_requests == 0 and app.state.requests == []


async def test_the_server_would_have_served_the_secret(fixtures_dir):
    sc = load_scenario(fixtures_dir, "image_pull_backoff")
    registry, app = build_wire_registry(sc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://wire") as c:
        r = await c.get("/api/v1/namespaces/prod/secrets/regcred", headers={"Authorization": "Bearer x"})
    assert r.status_code == 200 and r.json()["data"] == SECRET_BODY and app.state.secret_requests == 1


async def test_investigations_never_surface_secret_data_on_any_k8s_read(fixtures_dir):
    sc = load_scenario(fixtures_dir, "expired_certificate")
    registry, app = build_wire_registry(sc)
    provider = registry.provider_for("k8s_get")
    for kind in ("pod", "configmap", "service", "node"):
        result = await provider.call("k8s_get", {"kind": kind}, CTX)
        assert SECRET_BODY["token"] not in result.content
    assert app.state.secret_requests == 0

"""Run a scenario through the real adapters instead of the fixture provider.

`build_wire_registry(scenario)` mounts `wire_server.create_wire_app(scenario)` behind `httpx.ASGITransport` and hands the
resulting in-process client to the real Prometheus, Loki, Kubernetes and GitHub adapters, so each tool call travels
through the same request building, retry, parsing and redaction code a production deployment uses.

Not on the wire: tickets stay fixture-backed (there is no ticket-system adapter that speaks one protocol), and runbooks
use the real `RunbookProvider` over `fixtures/<name>/runbooks`.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from ..adapters.github import GitHubProvider
from ..adapters.kubernetes import KubernetesProvider
from ..adapters.loki import LokiProvider
from ..adapters.prometheus import PrometheusProvider
from ..providers.base import ProviderRegistry, ToolResult
from ..runbooks import RunbookProvider, RunbookStore
from .scenario import Scenario
from .wire_server import create_wire_app

WIRE_BASE = "http://wire"
WIRE_TOKEN = "wire-lab-token"        # accepted by the wire server's Kubernetes endpoints; protects nothing


class RecordIds:
    """Provider wrapper that maps ids an adapter derived by itself (content hash, `gh-<sha>`, `k8s-<kind>-<name>`) to
    the scenario record id the wire server knows for that object.

    Adapters that read the stamped `record_id` already return record ids; for those the map has no entry and the id is
    left alone, so this wrapper is a no-op once every adapter honours stamps."""

    def __init__(self, inner: Any, id_map: dict[str, str]):
        self.inner, self.id_map = inner, id_map
        self.name, self.tools = inner.name, inner.tools

    async def call(self, tool: str, args: dict[str, Any], ctx: Any) -> ToolResult:
        result = await self.inner.call(tool, args, ctx)
        if result.is_error:
            return result
        data = json.loads(result.content)
        for row in data.get("results", []):
            if isinstance(row, dict) and row.get("id") in self.id_map:
                row["id"] = self.id_map[row["id"]]
        return dataclasses.replace(result, content=json.dumps(data, default=str))


def _services(scenario: Scenario) -> list[str]:
    fx = scenario.provider()
    names = {scenario.alert["service"], *(d.get("service") for d in fx.deploys)}
    return sorted(n for n in names if isinstance(n, str) and n)


def build_wire_registry(scenario: Scenario) -> tuple[ProviderRegistry, Any]:
    """(registry, wire app). The app is returned so tests can inspect `app.state.requests`."""
    app = create_wire_app(scenario)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=WIRE_BASE)
    repos = {service: f"wire/{service}" for service in _services(scenario)}
    live = [PrometheusProvider(WIRE_BASE, client=client),
            LokiProvider(WIRE_BASE, client=client),
            KubernetesProvider(WIRE_BASE, WIRE_TOKEN, client=client),
            GitHubProvider(WIRE_TOKEN, repos, client=client),
            RunbookProvider(RunbookStore(Path(scenario.path) / "runbooks"))]
    # Registered after the fixture provider, so every tool a wire adapter serves overrides its fixture twin.
    registry = ProviderRegistry([scenario.provider()])
    for provider in live:
        registry.register(RecordIds(provider, app.state.id_map))
    return registry, app


@contextlib.contextmanager
def wire_transport(fixtures_dir: str | Path) -> Iterator[None]:
    """While active, `NightWatch` runs of a fixture scenario use `build_wire_registry` for their data sources.

    The orchestrator builds its registry with `build_registry_from_env(settings, fixture_provider)`; this swaps that one
    name for a function that serves the same scenario over the wire. Nothing else about the run changes."""
    from .. import orchestrator
    from .scenario import load_scenario

    original = orchestrator.build_registry_from_env

    def build(settings: Any, scenario_provider: Any = None, *args: Any, **kwargs: Any) -> ProviderRegistry:
        if scenario_provider is None:
            return original(settings, scenario_provider, *args, **kwargs)
        registry, _app = build_wire_registry(load_scenario(fixtures_dir, Path(scenario_provider.dir).name))
        return registry

    orchestrator.build_registry_from_env = build
    try:
        yield
    finally:
        orchestrator.build_registry_from_env = original

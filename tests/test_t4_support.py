"""Shared helpers for the investigator tests (T4/T5). Not a test module."""
from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from nightwatch.agents.contracts import AgentEnv, Role
from nightwatch.agents.roles import FileRoleRegistry
from nightwatch.config import Settings
from nightwatch.journal import Journal
from nightwatch.llm import FakeLLM
from nightwatch.providers import FixtureProvider, ProviderRegistry, ToolResult
from nightwatch.providers.base import CallContext
from nightwatch.providers.simple_gateway import SimpleGateway

ROOT = Path(__file__).resolve().parent.parent
WINDOW = {"start": "2026-03-02T13:00:00Z", "end": "2026-03-02T15:00:00Z"}

VALID_BODY = """\
---
agent_id: sa_1
purpose: why is checkout-api restarting
status: succeeded
tools_used: [logs_query]
citations: [log-002]
self_assessed_strength: strong
follow_ups_suggested: []
---
## Summary
Container OOMKilled at its 256Mi limit.
## Evidence
log-002: container killed reason=OOMKilled.
## Reasoning
Exit code 137 and the limit match the restart loop.
## What I ruled out
A bad deploy: no deploy record changes the memory limit.
"""


class HangingProvider:
    """A provider with one tool that never returns (hung dependency)."""
    name = "hang"

    def __init__(self, spec):
        self.tools = [spec]

    async def call(self, tool, args, ctx: CallContext) -> ToolResult:
        await asyncio.Event().wait()
        return ToolResult("unreachable")


async def make_env(db, llm: FakeLLM, *, roles: list[Role] | None = None, settings: Settings | None = None,
                   providers=None, scenario: str = "oom_killed") -> AgentEnv:
    inc = await db.fetchval("INSERT INTO incidents(title, service) VALUES('t','checkout-api') RETURNING id")
    run = await db.fetchval("INSERT INTO runs(incident_id) VALUES($1) RETURNING id", inc)
    if providers is None:
        providers = [FixtureProvider.for_scenario(ROOT / "fixtures", scenario)]
    gw = SimpleGateway(ProviderRegistry(providers))
    reg = FileRoleRegistry(roles) if roles is not None else FileRoleRegistry.from_dir()
    return AgentEnv(db=db, journal=Journal(db), llm=llm, gateway=gw, roles=reg,
                    settings=settings or Settings(), run_id=run, incident_id=inc)


def role(name="generalist", tools=("logs",), max_turns=10, max_seconds=30) -> Role:
    return Role(name, "test role", tuple(tools), max_turns, max_seconds, 1, "# Role\nYou must NOT guess.")


def doc_meta(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])

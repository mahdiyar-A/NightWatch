"""Interfaces shared by the investigator loop (agents/), triage and synthesis.

Frozen on purpose: triage/synthesis/dispatch code and the sub-agent runner are built in
parallel against these shapes. Add fields only with defaults.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config import Settings
from ..db import Database
from ..journal import Journal
from ..llm import LLM
from ..models import InvestigatorTask
from ..progress import NullProgress, ProgressSink
from ..providers.base import ToolGateway


@dataclass(frozen=True)
class Role:
    name: str
    description: str
    tools: tuple[str, ...]            # capability tags this role needs/uses
    max_turns: int
    max_seconds: int
    rank: int
    body: str                         # markdown prompt body (frontmatter stripped)
    model: str | None = None


class RoleRegistry(Protocol):
    def get(self, name: str) -> Role | None: ...

    def list_available_roles(self, available_capabilities: set[str]) -> list[Role]:
        """Roles whose capability tags are ALL available (the model is only offered what has tools)."""
        ...

    def names(self) -> set[str]: ...


@dataclass
class AgentEnv:
    """Everything one investigator needs. One per run; shared by parallel sub-agents."""
    db: Database
    journal: Journal
    llm: LLM
    gateway: ToolGateway
    roles: RoleRegistry
    settings: Settings
    run_id: int
    incident_id: int
    org: str = "default"
    progress: ProgressSink = field(default_factory=NullProgress)


@dataclass
class FindingRef:
    """What run_subagent returns: a pointer to the stored finding (row + blob), never the body."""
    agent_id: str
    role: str
    wave: int
    status: str                       # succeeded|failed|timeout|cancelled|inconclusive
    strength: str | None
    storage_uri: str | None
    error_message: str | None = None
    citations: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


# Public entry point implemented in nightwatch/agents/subagent.py:
#   async def run_subagent(env: AgentEnv, inp: InvestigatorTask, *, wave: int, incident_brief: str) -> FindingRef
# It never raises: any failure becomes a stored `failed` stub and a FindingRef.
# Public entry points implemented in nightwatch/triage and nightwatch/synthesis:
#   async def triage_incident(env: AgentEnv, incident_brief: str, severity: str|None, services: list[str]) -> TriageDecision
#   async def synthesize(env: AgentEnv, incident_brief: str, wave: int) -> SynthesisResult   (see synthesis package)
#   async def run_investigation(env: AgentEnv, incident_brief: str, severity, services) -> Report   (dispatcher; triage ->
#       parallel run_subagent -> synthesize, <= max_synthesis_waves)
__all__ = ["Role", "RoleRegistry", "AgentEnv", "FindingRef", "InvestigatorTask"]

"""Tool surface contracts: specs with safety metadata, providers, the gateway protocol."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..db import Database
from ..journal import Journal
from ..progress import NullProgress, ProgressSink


@dataclass(frozen=True)
class ToolSpec:
    """Metadata is the source of truth for safety and caching, never prompts or guesses."""
    name: str
    description: str
    input_schema: dict[str, Any]
    capability: str                    # tag roles select on, e.g. logs | metrics | change_history | ...
    category: str = "observability"
    mutates: bool = False              # true => never cached, never given to investigators
    cacheable: bool = True
    idempotent: bool = True
    timeout_s: float = 30.0


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    refused: bool = False              # blocked by a safety layer / mutation guard
    cached: bool = False
    meta: dict[str, Any] = field(default_factory=dict)   # e.g. {"layer": "...", "rule_id": "..."}


@dataclass
class CallContext:
    run_id: int
    incident_id: int
    agent_id: str
    role: str
    org: str = "default"
    wave: int = 0
    db: Database | None = None
    journal: Journal | None = None
    progress: ProgressSink = field(default_factory=NullProgress)
    user_text: str = ""                # request context for the safety judge
    allow_mutating: bool = False       # only the effect executor ever sets this


class ToolProvider(Protocol):
    name: str
    tools: list[ToolSpec]

    async def call(self, tool: str, args: dict[str, Any], ctx: CallContext) -> ToolResult: ...


class ToolGateway(Protocol):
    """Single choke point for every tool call (safety -> cache -> execute -> redact -> cap -> record)."""

    def specs_for(self, capabilities: list[str]) -> list[ToolSpec]:
        """Read-only specs whose capability tag is in `capabilities` (mutating tools never appear)."""
        ...

    def available_capabilities(self) -> set[str]: ...

    async def call(self, ctx: CallContext, tool: str, args: dict[str, Any]) -> ToolResult: ...


class ProviderRegistry:
    def __init__(self, providers: list[ToolProvider] | None = None):
        self._providers: list[ToolProvider] = []
        self._by_tool: dict[str, ToolProvider] = {}
        self._specs: dict[str, ToolSpec] = {}
        for p in providers or []:
            self.register(p)

    def register(self, p: ToolProvider) -> None:
        self._providers.append(p)
        for spec in p.tools:
            self._by_tool[spec.name] = p
            self._specs[spec.name] = spec

    def spec(self, tool: str) -> ToolSpec | None:
        return self._specs.get(tool)

    def provider_for(self, tool: str) -> ToolProvider | None:
        return self._by_tool.get(tool)

    def all_specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def available_capabilities(self) -> set[str]:
        return {s.capability for s in self._specs.values() if not s.mutates}

    def read_only_specs(self, capabilities: list[str]) -> list[ToolSpec]:
        caps = set(capabilities)
        return [s for s in self._specs.values() if s.capability in caps and not s.mutates]

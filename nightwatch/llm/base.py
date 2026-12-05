"""Provider-neutral LLM interface: chat with tool calling, plus typed structured output.

Everything that talks to a model goes through `LLM`. Production uses `AnthropicLLM`;
tests and the offline demo use `FakeLLM`. Model ids are always passed in from config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]
    # Provider-specific data that must be echoed back with the call on the next turn (e.g. Gemini's thought
    # signature). Opaque to everything except the client that produced it.
    extra: dict[str, Any] | None = None


@dataclass
class Message:
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)   # on assistant messages
    tool_call_id: str | None = None                            # on tool messages
    is_error: bool = False                                     # on tool messages


@dataclass
class ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "end_turn"


class LLMError(Exception):
    """Any model/transport failure. Callers decide the fallback; the interface never hides it."""

    def __init__(self, message: str, *, retryable: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class LLM(Protocol):
    async def complete(
        self, *, system: str, messages: list[Message], tools: list[ToolDef] | None = None,
        model: str | None = None, max_tokens: int = 4096,
        tool_choice: Literal["auto", "any", "none"] | str = "auto", purpose: str = "",
    ) -> LLMResponse:
        """One model turn. `tool_choice="any"` forces some tool call; a tool name forces that tool.
        `purpose` is a free-form label (triage, investigator, synthesis, judge, summarize) used by
        metrics and by the fake model to route scripted answers."""
        ...

    async def structured(
        self, *, system: str, messages: list[Message], schema: type[T],
        model: str | None = None, max_tokens: int = 4096, purpose: str = "",
    ) -> T:
        """Return a validated instance of `schema` (forced single tool call). Raises LLMError
        or pydantic.ValidationError on failure."""
        ...

"""Deterministic fake model: scripted queue and/or a responder callback. No network.

    llm = FakeLLM([
        LLMResponse(tool_calls=[ToolCall("1", "logs_query", {...})]),
        ToolCallScript("submit_findings", {"body": "..."}),
        Exception("boom"),                      # raised on that turn
    ])
    llm = FakeLLM(responder=lambda req: ...)    # called when the queue is empty

Every request is recorded in `llm.calls` for assertions.
"""
from __future__ import annotations

import itertools
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import BaseModel

from .base import LLM, LLMError, LLMResponse, Message, ToolCall, ToolDef, Usage

_ids = itertools.count(1)


def tool_response(name: str, args: dict[str, Any], text: str = "") -> LLMResponse:
    return LLMResponse(text=text, tool_calls=[ToolCall(f"fake_{next(_ids)}", name, args)],
                       usage=Usage(10, 5), stop_reason="tool_use")


def text_response(text: str) -> LLMResponse:
    return LLMResponse(text=text, usage=Usage(10, 5))


@dataclass
class Request:
    system: str
    messages: list[Message]
    tools: list[ToolDef] | None
    model: str | None
    purpose: str
    tool_choice: str
    schema: type[BaseModel] | None = None


Scripted = LLMResponse | BaseModel | Exception | Callable[[Request], Any]


class FakeLLM:
    def __init__(self, script: list[Scripted] | None = None,
                 responder: Callable[[Request], Any] | None = None):
        self.queue: deque[Scripted] = deque(script or [])
        self.responder = responder
        self.calls: list[Request] = []

    def push(self, *items: Scripted) -> None:
        self.queue.extend(items)

    def _next(self, req: Request) -> Any:
        self.calls.append(req)
        item: Any = self.queue.popleft() if self.queue else None
        if item is None and self.responder is not None:
            item = self.responder
        if item is None:
            raise LLMError("FakeLLM script exhausted")
        if callable(item) and not isinstance(item, (LLMResponse, BaseModel)):
            item = item(req)
        if isinstance(item, Exception):
            raise item
        return item

    async def complete(self, *, system, messages, tools=None, model=None, max_tokens=4096,
                       tool_choice="auto", purpose="") -> LLMResponse:
        out = self._next(Request(system, list(messages), tools, model, purpose, tool_choice))
        if isinstance(out, str):
            return text_response(out)
        if not isinstance(out, LLMResponse):
            raise LLMError(f"FakeLLM.complete got non-response {type(out)!r}")
        return out

    async def structured(self, *, system, messages, schema, model=None, max_tokens=4096, purpose=""):
        out = self._next(Request(system, list(messages), None, model, purpose, "structured", schema))
        if isinstance(out, BaseModel):
            return schema.model_validate(out.model_dump())
        if isinstance(out, dict):
            return schema.model_validate(out)
        if isinstance(out, LLMResponse) and out.tool_calls:
            return schema.model_validate(out.tool_calls[0].args)
        raise LLMError(f"FakeLLM.structured got unusable item {type(out)!r}")


_: type[LLM] = FakeLLM  # structural check

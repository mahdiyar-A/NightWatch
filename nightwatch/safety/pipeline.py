"""Safety pipeline for command-executing tools: input rail -> signatures -> org policy -> judge.

A tool is command-executing when its input schema has a `command` property (metadata, not a
guess from the tool name). Every layer can block; the first block wins and later layers do
not run (the judge is never asked about something a deterministic rule already refused).
Every layer FAILS CLOSED: an exception inside a layer becomes a block with rule
`<layer>.error`, because a safety check that could not run has not approved anything.
"""
from __future__ import annotations

import logging
import shlex
from typing import Any, Awaitable, Callable

from .. import metrics
from ..config import Settings
from ..llm.base import LLM
from ..providers.base import CallContext, ToolSpec
from .input_rail import check_input
from .judge import LLMJudge
from .policy import PolicyStore
from .signatures import match_signature
from .verdict import LAYER_INPUT_RAIL, LAYER_JUDGE, LAYER_POLICY, LAYER_SIGNATURE, Verdict

log = logging.getLogger("nightwatch.safety")


def is_command_tool(spec: ToolSpec) -> bool:
    props = (spec.input_schema or {}).get("properties") or {}
    return isinstance(props, dict) and "command" in props


def command_of(args: dict[str, Any]) -> str | None:
    """The command string to evaluate, or None when it cannot be read (-> block)."""
    cmd = args.get("command") if isinstance(args, dict) else None
    if isinstance(cmd, str):
        return cmd
    if isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd):
        return shlex.join(cmd)
    return None


class SafetyPipeline:
    def __init__(self, *, llm: LLM, settings: Settings, policy_store: PolicyStore,
                 judge: LLMJudge | None = None):
        self.settings = settings
        self.policy_store = policy_store
        self.judge = judge or LLMJudge(llm, settings)

    async def check_command(self, ctx: CallContext, tool: str, command: str | None) -> Verdict:
        if command is None or not command.strip():
            v = Verdict.block(LAYER_POLICY, "policy.command_unreadable", "missing or non-string `command`")
            metrics.inc("safety_blocks", layer=v.layer)
            return v
        layers: list[tuple[str, Callable[[], Awaitable[Verdict]]]] = [
            (LAYER_INPUT_RAIL, lambda: self._input_rail(ctx)),
            (LAYER_SIGNATURE, lambda: self._signatures(command)),
            (LAYER_POLICY, lambda: self._policy(ctx, command)),
            (LAYER_JUDGE, lambda: self.judge.review(ctx, tool, command)),
        ]
        for name, run in layers:
            try:
                verdict = await run()
            except Exception as e:
                # FAIL CLOSED: the layer could not decide, so the command does not run.
                log.warning("safety layer %s raised %s; blocking", name, type(e).__name__)
                verdict = Verdict.block(name, f"{name}.error", f"{name} unavailable ({type(e).__name__})")
            if not verdict.allowed:
                metrics.inc("safety_blocks", layer=verdict.layer or name)
                return verdict
        return Verdict.allow()

    async def _input_rail(self, ctx: CallContext) -> Verdict:
        r = check_input(ctx.user_text)
        if r.allowed:
            return Verdict.allow(LAYER_INPUT_RAIL)
        return Verdict.block(LAYER_INPUT_RAIL, r.rule_id,
                             "the alert/request text looks like a prompt-injection attempt")

    async def _signatures(self, command: str) -> Verdict:
        sig = match_signature(command)
        if sig is None:
            return Verdict.allow(LAYER_SIGNATURE)
        return Verdict.block(LAYER_SIGNATURE, f"signature.{sig.id}", f"matches {sig.category} signature {sig.id}")

    async def _policy(self, ctx: CallContext, command: str) -> Verdict:
        try:
            policy = await self.policy_store.load(ctx.org or self.settings.org)
        except Exception as e:
            # FAIL CLOSED: without the org's rules we cannot know what it forbids.
            return Verdict.block(LAYER_POLICY, "policy.fetch_error", f"policy rules unavailable ({type(e).__name__})")
        return policy.evaluate(command)

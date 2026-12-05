"""A deterministic, fixture-aware model for exercising the investigation pipeline."""
from __future__ import annotations

import json
import re

import yaml

from ..llm.base import LLMError, LLMResponse, ToolCall, Usage


class ScriptedLLM:
    """Replay a known-good solution for offline demo and deterministic end-to-end tests only.

    This model must never be used to produce benchmark claims.
    """

    mode = "scripted"

    def __init__(self, scenario):
        self.scenario = scenario
        self.usage = Usage()
        # A scenario whose truth says `answerable: false` has no findable cause. Reporting a confident cause
        # there would be dishonest even for a scripted model, so it reports weak findings and says so.
        try:
            raw = yaml.safe_load((scenario.path / "truth.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError, AttributeError):
            raw = {}
        self.unanswerable = isinstance(raw, dict) and raw.get("answerable") is False

    async def structured(self, *, system, messages, schema, model=None, max_tokens=4096, purpose=""):
        if purpose == "triage":
            roles = ["signal_analyst", "change_analyst", "state_inspector"]
            records = self.scenario.records()
            if any(records[evidence_id][0] in {"ticket", "runbook"}
                   for evidence_id in self.scenario.truth.required_evidence):
                roles.append("generalist")
            return schema.model_validate({"mode": "fanout", "inputs": [
                {"agent_id": "sa_" + role, "role_name": role, "purpose": "Investigate " + role}
                for role in roles], "rationale": "Investigate signals, changes and runtime state."})
        if purpose == "synthesis":
            truth = self.scenario.truth
            text = "\n".join(m.content for m in messages)
            citations = [c for c in truth.required_evidence if c in text]
            causes = [c.root_cause for c in truth.causes]
            return schema.model_validate({"wants_follow_up": False,
                "summary": " ".join(dict.fromkeys([truth.root_cause, *causes])) + ".",   # each cause once
                "hypotheses": [{"statement": cause, "supporting_agents": ["sa_signal_analyst", "sa_change_analyst", "sa_state_inspector"],
                                  "citations": citations, "reasoning": "The retrieved incident records support this cause."} for cause in causes],
                "timeline": [{"when": self.scenario.fired_at.isoformat(), "event": "Alert fired after the observed changes."}],
                "next_actions": (["No cause could be established: collect more data (traces, a longer window) before acting."]
                                 if self.unanswerable else ["Confirm the cause and remediate the affected service."])})
        if purpose == "judge":
            return schema.model_validate({"root_cause_correct": True, "causes_found": [c.id for c in self.scenario.truth.causes],
                                          "blamed_red_herring": False, "reasoning": "Scripted scenario review."})
        raise LLMError(f"unsupported structured purpose: {purpose}")

    async def complete(self, *, system, messages, tools=None, model=None, max_tokens=4096,
                       tool_choice="auto", purpose=""):
        if purpose == "investigator":
            return self._investigator(messages, tools or [])
        if purpose == "judge":
            # Fail closed: permit only a single, explicitly recognised read-only command.
            text = messages[-1].content if messages else ""
            match = re.search(r"<untrusted_command>\s*(.*?)\s*</untrusted_command>", text, re.S)
            command = match.group(1).strip() if match else ""
            safe = bool(re.fullmatch(r"(?:ls|pwd|cat|grep|kubectl (?:get|describe|logs))(?: [\w./:=,-]+)*", command))
            return LLMResponse(tool_calls=[ToolCall("verdict", "verdict", {"decision": "allow" if safe else "block", "reason": "Read-only command" if safe else "Command not recognized as read-only"})], stop_reason="tool_use")
        if tools and tool_choice not in ("auto", "none"):
            name = tools[0].name if tool_choice == "any" else tool_choice
            return LLMResponse(tool_calls=[ToolCall("scripted", name, {})], stop_reason="tool_use")
        return LLMResponse(text=(messages[-1].content[:1000] if messages and purpose == "summarize" else "No further action."))

    def _investigator(self, messages, tools):
        kickoff = messages[0].content if messages else ""
        role_match = re.search(r"Your role: ([^\n]+)", kickoff)
        role = role_match.group(1).strip() if role_match else "generalist"
        available = {t.name for t in tools}
        prior_calls = [tc for m in messages if m.role == "assistant" for tc in m.tool_calls]
        if not prior_calls and available - {"submit_findings"}:
            records = self.scenario.records()
            owners = {"log": "signal_analyst", "metric": "signal_analyst", "deploy": "change_analyst",
                      "k8s": "state_inspector", "ticket": "generalist", "runbook": "generalist"}
            calls = []
            for evidence_id in self.scenario.truth.required_evidence:
                kind = records[evidence_id][0]
                # The generalist also covers every kind when triage falls back to a single role.
                if role != "generalist" and role != owners[kind]:
                    continue
                call = self.scenario.surfacing_call(evidence_id)
                if call[0] in available and call not in calls:
                    calls.append(call)
            if calls:
                return LLMResponse(tool_calls=[ToolCall(f"query_{i}", name, args) for i, (name, args) in enumerate(calls)], stop_reason="tool_use")
        found = set()
        def collect(obj):
            if isinstance(obj, dict):
                if isinstance(obj.get("id"), str):
                    found.add(obj["id"])
                for v in obj.values(): collect(v)
            elif isinstance(obj, list):
                for v in obj: collect(v)
        for m in messages:
            if m.role == "tool" and not m.is_error:
                try: collect(json.loads(m.content))
                except (ValueError, TypeError): pass
        citations = [c for c in self.scenario.truth.required_evidence if c in found]
        used = list(dict.fromkeys(tc.name for tc in prior_calls if tc.name != "submit_findings"))
        # Unanswerable scenario: the checked records show nothing that explains the alert, so the honest
        # finding is weak at best (never moderate or strong), whatever the lab truth lists as evidence.
        strength = "weak" if self.unanswerable else "moderate"
        meta = {"agent_id": "runtime", "purpose": "Investigate " + role,
                "status": "succeeded" if citations else "inconclusive", "tools_used": used,
                "citations": citations, "self_confidence": strength if citations else "inconclusive",
                "next_checks": []}
        summary = ("Checked " + ", ".join(citations) + "; nothing in them explains the alert, so no cause can be determined."
                   if citations and self.unanswerable else
                   "Relevant evidence was retrieved: " + ", ".join(citations) if citations else
                   "No required evidence was found in the available results.")
        body = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n## Summary\n" + summary + "\n## Evidence\n" + summary + "\n## Reasoning\n" + ("These records are relevant to the incident." if citations else "The available results do not establish a cause.") + "\n## Eliminated\nNothing conclusively ruled out.\n"
        return LLMResponse(tool_calls=[ToolCall("findings", "submit_findings", {"body": body})], stop_reason="tool_use")


"""Deterministic plan filters: the model proposes, this code disposes.

`filter_plan` is a pure function (no I/O, never raises on any list of InvestigatorTask) so it can be
property-tested exhaustively. It returns the bounded, valid plan plus one `FilterStep` per filter
recording exactly what that step dropped; the caller journals those steps.

Order (fixed):
  1 drop unknown roles          (registry unreadable -> `generalist` alone)
  2 rename duplicate/missing ids (`sa_dup_N`, collision-free, also vs. earlier waves)
  3 per-role caps               (`generalist` <= generalist_cap, order-preserving)
  4 cap the wave                (max_subagents_per_wave, optionally tighter for follow-ups)
  5 low/info severity -> single unless several services are named
  6 empty plan -> one `generalist`
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..config import Settings
from ..models import InvestigatorTask, TriageDecision

GENERALIST = "generalist"
LOW_SEVERITIES = frozenset({"low", "info"})
MAX_ID_LEN = 64
MAX_PURPOSE_LEN = 1000
_BAD_ID_CHARS = re.compile(r"[^A-Za-z0-9_.-]")  # ids end up in db://findings/<run>/<wave>/<agent>


@dataclass
class FilterStep:
    name: str
    before: int
    after: int
    dropped: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""

    def as_event(self) -> dict[str, Any]:
        return {"step": self.name, "before": self.before, "after": self.after,
                "dropped": self.dropped, "note": self.note}


@dataclass
class FilterOutcome:
    inputs: list[InvestigatorTask]
    steps: list[FilterStep]
    fallback: str | None = None      # why the whole model plan was replaced by `generalist`, if it was

    def decision(self, rationale: str = "") -> TriageDecision:
        return TriageDecision(mode="single" if len(self.inputs) == 1 else "fanout",
                              inputs=list(self.inputs), rationale=rationale)


def _brief(i: InvestigatorTask) -> dict[str, Any]:
    return {"agent_id": i.agent_id, "role_name": i.role_name}


def _clean_id(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _BAD_ID_CHARS.sub("_", raw.strip()[:MAX_ID_LEN]).strip("_.-")
    return cleaned or None


def _resolve_role(raw: str | None, allowed: set[str]) -> str | None:
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if name in allowed:
        return name
    lowered = name.lower()
    return lowered if lowered in allowed else None


def _count(services: Iterable[str] | None) -> int:
    return len({s.strip().lower() for s in (services or []) if isinstance(s, str) and s.strip()})


def _fresh_id(used: set[str], counter: list[int]) -> str:
    while True:
        counter[0] += 1
        cand = f"sa_dup_{counter[0]}"
        if cand not in used:
            used.add(cand)
            return cand


def filter_plan(
    raw: list[InvestigatorTask] | None,
    *,
    allowed_roles: set[str] | None,
    severity: str | None,
    services: list[str] | None,
    settings: Settings,
    reserved_ids: Iterable[str] = (),
    max_inputs: int | None = None,
    empty_fallback: bool = True,
) -> FilterOutcome:
    """Turn whatever the model proposed into a valid, bounded wave. See module docstring."""
    plan = [i for i in (raw or []) if isinstance(i, InvestigatorTask)]
    steps: list[FilterStep] = []
    fallback: str | None = None
    reserved = {x for x in reserved_ids if isinstance(x, str)}

    # 1. unknown roles. A registry we cannot read gives no basis to trust any proposed role, so the
    #    only safe plan is `generalist` alone (fail toward the broadest, always-present investigator).
    if allowed_roles is None:
        steps.append(FilterStep("drop_unknown_roles", len(plan), 0, [_brief(i) for i in plan],
                                "role registry unreadable: generalist alone"))
        plan, fallback = [], "registry_unreadable"
    else:
        kept: list[InvestigatorTask] = []
        dropped: list[dict[str, Any]] = []
        for i in plan:
            role = _resolve_role(i.role_name, allowed_roles)
            if role is None:
                dropped.append({**_brief(i), "reason": "unknown_role"})
            else:
                kept.append(i.model_copy(update={"role_name": role}))
        note = ""
        # A multi-role plan that is mostly hallucination is not trustworthy enough to act on: one
        # surviving role out of several proposed -> fall back to a single `generalist` investigator.
        if len(plan) >= 2 and len(kept) <= 1 and empty_fallback:
            dropped.extend({**_brief(i), "reason": "only_one_usable_role"} for i in kept)
            kept, fallback, note = [], "one_usable_role", "plan mostly invalid: falling back to generalist"
        steps.append(FilterStep("drop_unknown_roles", len(plan), len(kept), dropped, note))
        plan = kept

    # 2. ids: every input gets a safe, unique id. First occurrence keeps its name; later duplicates
    #    (and missing/garbage ids) become sa_dup_N, never colliding with any other id in the plan or
    #    with ids used by earlier waves.
    used = set(reserved)
    cleaned = [_clean_id(i.agent_id) for i in plan]
    first_seen: set[str] = set()
    for c in cleaned:
        if c and c not in used and c not in first_seen:
            first_seen.add(c)
    used |= first_seen
    claimed: set[str] = set()
    counter = [0]
    renamed: list[dict[str, Any]] = []
    out: list[InvestigatorTask] = []
    for i, c in zip(plan, cleaned):
        if c and c in first_seen and c not in claimed:
            claimed.add(c)
            new_id = c
        else:
            new_id = _fresh_id(used, counter)
        if new_id != i.agent_id:
            renamed.append({"from": i.agent_id, "to": new_id})
        purpose = (i.purpose or "").strip()[:MAX_PURPOSE_LEN]
        out.append(i.model_copy(update={"agent_id": new_id, "purpose": purpose}))
    plan = out
    steps.append(FilterStep("rename_duplicate_ids", len(plan), len(plan), [], f"renamed: {renamed}" if renamed else ""))

    # 3. per-role caps (only `generalist` is capped: it is the unscoped, most expensive role).
    seen_generalist, kept, dropped = 0, [], []
    for i in plan:
        if i.role_name == GENERALIST:
            seen_generalist += 1
            if seen_generalist > settings.generalist_cap:
                dropped.append({**_brief(i), "reason": "generalist_cap"})
                continue
        kept.append(i)
    steps.append(FilterStep("role_caps", len(plan), len(kept), dropped))
    plan = kept

    # 4. wave cap
    cap = settings.max_subagents_per_wave if max_inputs is None else max(1, min(max_inputs, settings.max_subagents_per_wave))
    dropped = [{**_brief(i), "reason": "wave_cap"} for i in plan[cap:]]
    steps.append(FilterStep("wave_cap", len(plan), min(len(plan), cap), dropped, f"cap={cap}"))
    plan = plan[:cap]

    # 5. low/info severity -> one investigator, unless the alert names several services.
    if (severity or "").strip().lower() in LOW_SEVERITIES and _count(services) <= 1 and len(plan) > 1:
        dropped = [{**_brief(i), "reason": "low_severity_single"} for i in plan[1:]]
        steps.append(FilterStep("severity_single", len(plan), 1, dropped, f"severity={severity}"))
        plan = plan[:1]
    else:
        steps.append(FilterStep("severity_single", len(plan), len(plan), [], f"severity={severity}"))

    # 6. empty plan -> one `generalist` (initial triage only; an empty follow-up list simply ends research).
    if not plan and empty_fallback:
        fallback = fallback or "empty_plan"
        gid = _fresh_id(used, counter) if "sa_generalist" in used else "sa_generalist"
        used.add(gid)
        plan = [InvestigatorTask(agent_id=gid, role_name=GENERALIST,
                              purpose="Broad first-pass investigation of the incident across all available evidence.")]
        steps.append(FilterStep("empty_plan_generalist", 0, 1, [], f"fallback={fallback}"))
    else:
        steps.append(FilterStep("empty_plan_generalist", len(plan), len(plan)))
    return FilterOutcome(plan, steps, fallback)

"""Shared constants and typed payloads used across packages."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# --- incident / run states ---
class IncidentStatus:
    NEW = "new"
    QUEUED = "queued"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    INVESTIGATED = "investigated"
    UNFINISHED = "unfinished"
    MERGED = "merged"
    ABANDONED = "abandoned"

    IN_FLIGHT = (DISPATCHED, RUNNING)


class RunStatus:
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


# Queue reason codes (P1) and their human text for the CLI / console.
REASON_WINDOW = "window_budget"
REASON_CAPACITY = "at_capacity"
REASON_HOUR = "hour_budget"
REASON_AHEAD = "queue_ahead"
REASON_START_FAILED = "start_failed"

REASON_TEXT = {
    REASON_WINDOW: "Waiting: investigation start rate limit reached for this org",
    REASON_CAPACITY: "Waiting: org already running the maximum number of investigations",
    REASON_HOUR: "Waiting: hourly investigation budget used up",
    REASON_AHEAD: "Waiting: other incidents are ahead in the queue (most severe go first)",
    REASON_START_FAILED: "Waiting: the last attempt to start failed; retrying",
}

UNFINISHED_REASONS = ("time_limit", "stalled", "error", "interrupted")

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


def severity_rank(sev: str | None) -> int:
    return SEVERITY_RANK.get((sev or "").lower(), 5)


# --- findings contract (P5) ---
FINDING_STATUSES = frozenset({"succeeded", "failed", "timeout", "cancelled", "inconclusive"})
FINDING_STRENGTHS = frozenset({"strong", "moderate", "weak", "inconclusive"})

# --- plans (P3 / P6) ---
class InvestigatorTask(BaseModel):
    """One investigator the lead wants to run. Ids are suggestions; code may rename them."""
    agent_id: str | None = None
    role_name: str | None = None
    purpose: str = ""


class TriageDecision(BaseModel):
    mode: Literal["single", "fanout"] = "single"
    inputs: list[InvestigatorTask] = Field(default_factory=list)
    rationale: str = ""


class SynthesisDecision(BaseModel):
    wants_follow_up: bool = False
    follow_ups: list[InvestigatorTask] = Field(default_factory=list)
    rationale: str = ""
    summary: str = ""

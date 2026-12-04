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
REASON_RATE = "rate_limited"
REASON_CONCURRENCY = "concurrency"
REASON_HOURLY = "hourly_limit"
REASON_WAITING = "waiting_turn"
REASON_DISPATCH_FAILED = "dispatch_failed"

REASON_TEXT = {
    REASON_RATE: "Waiting: investigation start rate limit reached for this org",
    REASON_CONCURRENCY: "Waiting: org already running the maximum number of investigations",
    REASON_HOURLY: "Waiting: hourly investigation budget used up",
    REASON_WAITING: "Waiting: other incidents are ahead in the queue (most severe go first)",
    REASON_DISPATCH_FAILED: "Waiting: the last attempt to start failed; retrying",
}

UNFINISHED_REASONS = ("time_limit", "stalled", "error", "interrupted")

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


def severity_rank(sev: str | None) -> int:
    return SEVERITY_RANK.get((sev or "").lower(), 5)


# --- findings contract (P5) ---
FINDING_STATUSES = frozenset({"succeeded", "failed", "timeout", "cancelled", "inconclusive"})
FINDING_STRENGTHS = frozenset({"strong", "moderate", "weak", "inconclusive"})

# --- plans (P3 / P6) ---
class SubAgentInput(BaseModel):
    """One investigator the lead wants to run. Ids are suggestions; code may rename them."""
    agent_id: str | None = None
    role_name: str | None = None
    purpose: str = ""


class TriageDecision(BaseModel):
    mode: Literal["single", "fanout"] = "single"
    inputs: list[SubAgentInput] = Field(default_factory=list)
    rationale: str = ""


class SynthesisDecision(BaseModel):
    needs_more_research: bool = False
    follow_up_inputs: list[SubAgentInput] = Field(default_factory=list)
    rationale: str = ""
    summary: str = ""

"""What the synthesis model is asked to return. Extends the frozen `SynthesisDecision` with report
material, all optional with defaults. Note what is NOT here: confidence and per-hypothesis strength.
Those are computed in code from stored finding strengths, never self-declared by the model."""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..models import SynthesisDecision


class HypothesisDraft(BaseModel):
    statement: str = ""
    supporting_agents: list[str] = Field(default_factory=list)   # agent ids of findings that support it
    citations: list[str] = Field(default_factory=list)           # record ids copied from findings
    reasoning: str = ""


class TimelineDraft(BaseModel):
    when: str = ""
    event: str = ""
    citation: str | None = None


class SynthesisOutput(SynthesisDecision):
    hypotheses: list[HypothesisDraft] = Field(default_factory=list)
    timeline: list[TimelineDraft] = Field(default_factory=list)
    ruled_out: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)

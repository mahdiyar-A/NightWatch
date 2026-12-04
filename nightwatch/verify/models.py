"""Result shapes of the verification pass. Kept free of synthesis imports so the report can embed them."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Verdict = Literal["holds", "weakened", "refuted", "unverified"]
# How much each verdict lowers confidence: holds leaves it, weakened/unverified cap at moderate, refuted at weak.
VERDICT_CAP: dict[str, str | None] = {"holds": None, "weakened": "moderate", "unverified": "moderate",
                                      "refuted": "weak"}
_SEVERITY = {"holds": 0, "unverified": 1, "weakened": 2, "refuted": 3}


class VerifyCheck(BaseModel):
    tool: str = ""
    args_hash: str | None = None
    result: Literal["supports", "contradicts", "neutral"] = "neutral"
    record_ids: list[str] = Field(default_factory=list)


class Alternative(BaseModel):
    statement: str
    citations: list[str] = Field(default_factory=list)


class Verification(BaseModel):
    verdict: Verdict = "unverified"
    objections: list[str] = Field(default_factory=list)
    checks: list[VerifyCheck] = Field(default_factory=list)
    mode: str = "shadow"                 # off | shadow | live (live = applied to confidence)
    source: str = ""                     # timeline | skeptic | both
    alternative: Alternative | None = None
    notes: list[str] = Field(default_factory=list)   # why something was skipped or unverified

    @property
    def applied(self) -> bool:
        return self.mode == "live"


def combine(verdicts: list[str]) -> str:
    """The most damaging verdict wins (refuted > weakened > unverified > holds). No verdict at all means
    nothing was actually checked, which is `unverified`, never `holds`."""
    return max(verdicts, key=lambda v: _SEVERITY.get(v, 1)) if verdicts else "unverified"

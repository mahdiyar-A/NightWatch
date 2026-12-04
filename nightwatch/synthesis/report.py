"""The report: six sections built mostly by code from stored findings.

The model contributes hypotheses, timeline, next actions and the narrative summary, but code checks every
claim it can: supporting agents must exist, citations must appear in some stored finding, hypothesis
strength and overall confidence are computed from stored finding strengths.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from .findings import BAD_STATUSES, STRENGTH_RANK, StoredFinding, one_line, strength_rank
from .schema import SynthesisOutput

CONFIDENCE_ORDER = ["inconclusive", "weak", "moderate", "strong"]   # ascending
MAX_HYPOTHESES, MAX_TIMELINE, MAX_LIST = 5, 20, 15


def confidence_rank(c: str) -> int:
    return CONFIDENCE_ORDER.index(c) if c in CONFIDENCE_ORDER else 0


class Hypothesis(BaseModel):
    rank: int
    statement: str
    strength: str = "inconclusive"             # computed from the supporting findings
    supporting_agents: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    reasoning: str = ""


class TimelineItem(BaseModel):
    when: str = ""
    event: str
    citation: str | None = None


class EvidenceItem(BaseModel):
    agent_id: str
    role: str
    wave: int
    strength: str | None
    summary: str
    citations: list[str] = Field(default_factory=list)


class Gap(BaseModel):
    agent_id: str
    role: str
    wave: int
    status: str
    reason: str


class Report(BaseModel):
    run_id: int | None = None
    incident_id: int | None = None
    incident_brief: str = ""
    summary: str = ""
    confidence: str = "inconclusive"           # strong | moderate | weak | inconclusive; COMPUTED
    confidence_reasons: list[str] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    timeline: list[TimelineItem] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    ruled_out: list[str] = Field(default_factory=list)
    not_checked: list[Gap] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    waves: int = 0
    investigators: int = 0
    unfinished_reason: str | None = None       # time_limit|stalled|error|interrupted
    partial: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_markdown(self) -> str:
        L: list[str] = ["# Incident investigation report", ""]
        if self.partial:
            L += [f"> PARTIAL REPORT: investigation ended early (reason: {self.unfinished_reason or 'unknown'}).", ""]
        L += [f"**Confidence:** {self.confidence}  ({'; '.join(self.confidence_reasons) or 'no findings'})", ""]
        if self.summary:
            L += [self.summary.strip(), ""]
        L += ["## Root-cause hypotheses (ranked)", ""]
        for h in self.hypotheses or []:
            cites = f" [cites: {', '.join(h.citations)}]" if h.citations else ""
            L.append(f"{h.rank}. **{h.statement}** (support: {h.strength}; from {', '.join(h.supporting_agents) or 'no finding'}){cites}")
            if h.reasoning:
                L.append(f"   - {one_line(h.reasoning, 400)}")
        if not self.hypotheses:
            L.append("No root-cause hypothesis is supported by the stored findings.")
        L += ["", "## Timeline", ""]
        L += [f"- {t.when or '?'}: {t.event}" + (f" [{t.citation}]" if t.citation else "") for t in self.timeline] \
            or ["No incident timeline could be established from the evidence."]
        L += ["", "## Evidence", ""]
        for e in self.evidence:
            cites = f" [cites: {', '.join(e.citations)}]" if e.citations else ""
            L.append(f"- **{e.agent_id}** ({e.role}, wave {e.wave}, {e.strength}): {e.summary}{cites}")
        if not self.evidence:
            L.append("No investigator produced graded evidence.")
        L += ["", "## What was ruled out", ""]
        L += [f"- {x}" for x in self.ruled_out] or ["Nothing was explicitly ruled out."]
        L += ["", "## Not checked", ""]
        L += [f"- **{g.agent_id}** ({g.role}, wave {g.wave}, {g.status}): {g.reason}" for g in self.not_checked] \
            or ["No gaps: every branch finished with a graded conclusion."]
        L += ["", "## Next actions", ""]
        L += [f"- {a}" for a in self.next_actions] or ["No further action suggested."]
        return "\n".join(L) + "\n"


def compute_confidence(findings: list[StoredFinding], top_strength: str | None, *,
                       unfinished: bool = False) -> tuple[str, list[str]]:
    """Confidence from stored strengths only. Starts at the strength of the top hypothesis' best supporting
    finding; capped at `moderate` if any branch failed/timed out/was cancelled/inconclusive or the run did
    not finish, because a gap means the conclusion was reached without all the evidence."""
    reasons: list[str] = []
    if not findings:
        return "inconclusive", ["no investigator findings were stored"]
    level = top_strength if top_strength in STRENGTH_RANK else "inconclusive"
    reasons.append(f"best supporting finding is {level}")
    gaps = [f for f in findings if f.status in BAD_STATUSES or f.strength not in STRENGTH_RANK]
    if gaps and confidence_rank(level) > confidence_rank("moderate"):
        level = "moderate"
        reasons.append(f"capped at moderate: {len(gaps)} branch(es) failed, timed out or were inconclusive")
    elif gaps:
        reasons.append(f"{len(gaps)} branch(es) incomplete")
    if unfinished and confidence_rank(level) > confidence_rank("moderate"):
        level = "moderate"
        reasons.append("capped at moderate: investigation did not finish")
    return level, reasons


def _gap_reason(f: StoredFinding) -> str:
    if f.status == "timeout":
        return "timed out before finishing; its checks did not complete"
    if f.status == "failed":
        return "investigator failed: " + one_line(f.error_message or f.body_error or "unknown error", 200)
    if f.status == "cancelled":
        return "cancelled before finishing"
    if f.status == "running":
        return "never reported a result"
    summary = f.section("Summary")
    return "inconclusive: " + one_line(summary or f.error_message or "evidence did not settle the question", 200)


def _first_line_of(text: str, limit: int = 600) -> str:
    return one_line(text, limit) if text else ""


def build_report(
    findings: list[StoredFinding], decision: SynthesisOutput | None, *, incident_brief: str = "",
    run_id: int | None = None, incident_id: int | None = None, waves: int = 0,
    unfinished_reason: str | None = None, error_note: str | None = None,
) -> Report:
    """Assemble the six sections. Works with no decision (synthesis failed) and with no findings."""
    by_agent = {f.agent_id: f for f in findings}
    all_cites = {c for f in findings for c in f.citations}
    usable = [f for f in findings if f.usable]
    dec = decision or SynthesisOutput()

    # hypotheses: validate model claims, compute strength, rank by that computed strength
    drafts: list[tuple[tuple[int, int, int], Hypothesis]] = []
    for idx, h in enumerate(dec.hypotheses[:MAX_HYPOTHESES * 2]):
        if not h.statement.strip():
            continue
        agents = [a for a in dict.fromkeys(h.supporting_agents) if a in by_agent]
        support = [by_agent[a] for a in agents if by_agent[a].usable]
        cites = [c for c in dict.fromkeys(h.citations) if c in all_cites]
        cites += [c for f in support for c in f.citations if c not in cites]
        best = max((strength_rank(f.strength) for f in support), default=0)
        strength = next((k for k, v in STRENGTH_RANK.items() if v == best), "inconclusive") if support else "inconclusive"
        reasoning = h.reasoning if support else (h.reasoning + " (no usable stored finding supports this)").strip()
        drafts.append(((-best, -len(support), idx), Hypothesis(
            rank=0, statement=one_line(h.statement, 400), strength=strength,
            supporting_agents=agents, citations=cites, reasoning=reasoning)))
    if not any(d.strength != "inconclusive" for _, d in drafts) and usable:
        # model gave nothing checkable: derive hypotheses straight from the best stored findings
        drafts = []
        for idx, f in enumerate(sorted(usable, key=lambda f: (-strength_rank(f.strength), f.wave))[:3]):
            stmt = _first_line_of(f.section("Summary") or f.purpose or f"Finding from {f.role}", 400)
            drafts.append(((-strength_rank(f.strength), -1, idx), Hypothesis(
                rank=0, statement=stmt, strength=f.strength or "weak", supporting_agents=[f.agent_id],
                citations=list(f.citations),
                reasoning="derived from the stored finding (synthesis gave no checkable hypothesis)")))
    drafts.sort(key=lambda kd: kd[0])
    hyps = [d.model_copy(update={"rank": n}) for n, (_, d) in enumerate(drafts[:MAX_HYPOTHESES], 1)]

    evidence = [EvidenceItem(agent_id=f.agent_id, role=f.role, wave=f.wave, strength=f.strength,
                             summary=_first_line_of(f.section("Summary") or f.purpose or "(no summary)"),
                             citations=list(f.citations)) for f in usable]

    gaps = [Gap(agent_id=f.agent_id, role=f.role, wave=f.wave, status=f.status, reason=_gap_reason(f))
            for f in findings if not f.usable]
    if not findings:
        gaps.append(Gap(agent_id="-", role="-", wave=0, status="failed", reason="no investigator results were stored"))
    if error_note:
        gaps.append(Gap(agent_id="-", role="investigation", wave=max(0, waves - 1), status="failed", reason=one_line(error_note, 300)))

    ruled = list(dict.fromkeys(
        [one_line(x, 300) for x in dec.ruled_out if str(x).strip()] +
        [one_line(ln.lstrip("-* ").strip(), 300) for f in usable for ln in f.section("What I ruled out").split("\n")
         if ln.strip() and not ln.strip().startswith("(")]))[:MAX_LIST]

    actions = [one_line(a, 300) for a in dec.next_actions if str(a).strip()]
    for g in gaps:
        if g.agent_id != "-":
            actions.append(f"Re-check the {g.role} branch ({g.status}) before relying on this report.")
    for f in usable:
        actions += f.follow_ups()
    actions = list(dict.fromkeys(actions))[:MAX_LIST]

    timeline = [TimelineItem(when=one_line(t.when, 60), event=one_line(t.event, 300), citation=t.citation)
                for t in dec.timeline[:MAX_TIMELINE] if t.event.strip()]

    top = hyps[0].strength if hyps else None
    confidence, reasons = compute_confidence(findings, top, unfinished=unfinished_reason is not None)
    summary = dec.summary.strip() or (
        f"Investigation ended early ({unfinished_reason}); this report is built from the stored findings only."
        if unfinished_reason else "No narrative summary was produced; see the sections below.")
    return Report(run_id=run_id, incident_id=incident_id, incident_brief=one_line(incident_brief, 2000),
                  summary=summary, confidence=confidence, confidence_reasons=reasons, hypotheses=hyps,
                  timeline=timeline, evidence=evidence, ruled_out=ruled, not_checked=gaps, next_actions=actions,
                  waves=waves, investigators=len(findings), unfinished_reason=unfinished_reason,
                  partial=unfinished_reason is not None)

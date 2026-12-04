"""P6 synthesis: stored findings -> decision -> report (computed confidence, six sections)."""
from .findings import StoredFinding, load_findings, render_findings
from .report import Report, build_report, compute_confidence, confidence_rank
from .schema import HypothesisDraft, SynthesisOutput, TimelineDraft
from .synthesize import SynthesisResult, synthesize

__all__ = ["synthesize", "SynthesisResult", "SynthesisOutput", "HypothesisDraft", "TimelineDraft", "Report",
           "build_report", "compute_confidence", "confidence_rank", "StoredFinding", "load_findings", "render_findings"]

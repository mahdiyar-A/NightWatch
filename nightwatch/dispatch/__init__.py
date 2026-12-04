"""Investigation dispatcher: triage -> parallel investigators -> synthesis -> report."""
from .investigation import run_investigation, run_wave

__all__ = ["run_investigation", "run_wave"]

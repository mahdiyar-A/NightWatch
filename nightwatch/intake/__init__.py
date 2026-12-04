"""P1 intake: normalize, fingerprint, dedupe, correlate, hand to admission."""
from .normalize import NormalizedAlert, fingerprint, normalize  # noqa: F401
from .ingest import IngestResult, ingest_alert  # noqa: F401

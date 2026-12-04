# Runbook: disk full
Find what grew: `du` by directory and growth rate over time. Typical causes: verbose logging left on, failed jobs leaving temp files, retention too long. Free space first (temp files), then fix the sources; resizing only buys time.

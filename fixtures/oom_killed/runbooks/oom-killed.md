# Runbook: OOMKilled containers
Check `lastState.terminated.reason`. Compare working set to the memory limit. Raise the limit or reduce the working set.

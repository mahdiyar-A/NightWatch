# Runbook: connection pool exhausted
Compare pool size with concurrent demand (`in_use`, `waiters`). Look for configuration changes to the pool, then for leaks: connections held 'idle in transaction' by one handler. Raising the pool hides a leak; fixing a too-small pool does not fix a leak.

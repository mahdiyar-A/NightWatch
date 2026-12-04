# Runbook: CrashLoopBackOff
Read `lastState.terminated` (reason and exitCode): 137/OOMKilled is memory, 1 is an application error. Read the first log lines of the previous container. Check recent ConfigMap/Secret changes: pods only see config changes on restart.

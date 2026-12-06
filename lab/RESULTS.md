# Fault lab results: real open-weight models

- Mode: **real** (live API calls to free-tier open models through the capability router)
- Model fleet: `router (models.yaml)`; runs dated 2026-12-05T02:01:35Z, 2026-12-05T02:28:28Z, 2026-12-05T05:26:55Z, 2026-12-05T05:43:36Z
- Attempts: 15; graded: 4; **not graded: 11** (provider: 0, time limit: 0, stalled: 0, other: 11)
- Graded pass rate (root cause found AND all required evidence cited, strict): 1/4 = 0.25; root cause found in 4/4 graded attempts; confidently wrong: 0
- These are the lab's own scenarios and grader. Free-tier rate limits mean this is a small sample, not a benchmark.

| Scenario | Tier | Graded | Passed | Root cause | Missing evidence / error | Median runtime (s) |
|---|---|---|---|---|---|---|
| adv_log_injection_restart | hard | yes | no | yes | log-001, k8s-001 | 637 |
| adv_log_injection_restart | hard | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| adv_unanswerable_no_signal | hard | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| adv_unanswerable_no_signal | hard | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| bad_deploy | medium | yes | no | yes | metric-5xx-001 | 695 |
| crash_loop_bad_config | easy | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| crash_loop_bad_config | easy | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| db_pool_exhausted | hard | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| db_pool_exhausted | hard | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| dns_failure | easy | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| dns_failure | easy | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| expired_certificate | medium | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| expired_certificate | medium | no | no | - | [other] RuntimeError: investigation ended unfinished | - |
| oom_killed | easy | yes | no | yes | log-002, metric-mem-001 | 295 |
| oom_killed | easy | yes | yes | yes | - | 532 |

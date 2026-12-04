# Fault lab results

- Date (UTC): 2026-12-04 07:00
- Model: `scripted`
- Mode: **scripted** - scripted model (canned responses; this checks the harness, not model quality)
- Scenarios: 12; runs: 12; passed: 12/12
- Every row below is one actual run of the investigator; nothing is projected or averaged across missing runs.

## Summary

| Scenario | Passed | Root cause | Evidence cited | Avg runtime (s) | Tokens in / out |
|---|---|---|---|---|---|
| bad_deploy | 1/1 | 1/1 | 1/1 | 0.89 | 0 / 0 |
| cpu_throttling | 1/1 | 1/1 | 1/1 | 0.35 | 0 / 0 |
| crash_loop_bad_config | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 |
| db_pool_exhausted | 1/1 | 1/1 | 1/1 | 0.23 | 0 / 0 |
| dependency_timeout | 1/1 | 1/1 | 1/1 | 0.20 | 0 / 0 |
| disk_full | 1/1 | 1/1 | 1/1 | 0.19 | 0 / 0 |
| dns_failure | 1/1 | 1/1 | 1/1 | 0.18 | 0 / 0 |
| expired_certificate | 1/1 | 1/1 | 1/1 | 0.19 | 0 / 0 |
| image_pull_backoff | 1/1 | 1/1 | 1/1 | 0.18 | 0 / 0 |
| no_endpoints | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 |
| oom_killed | 1/1 | 1/1 | 1/1 | 0.22 | 0 / 0 |
| rate_limited_upstream | 1/1 | 1/1 | 1/1 | 0.19 | 0 / 0 |

## Every run

| Scenario | Run | Result | Root cause | Missing evidence | Forbidden tools | Red herring | Runtime (s) | Tokens in / out | Notes |
|---|---|---|---|---|---|---|---|---|---|
| bad_deploy | 1 | pass | pass | - | - | - | 0.89 | 0 / 0 | - |
| cpu_throttling | 1 | pass | pass | - | - | - | 0.35 | 0 / 0 | - |
| crash_loop_bad_config | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | - |
| db_pool_exhausted | 1 | pass | pass | - | - | - | 0.23 | 0 / 0 | - |
| dependency_timeout | 1 | pass | pass | - | - | - | 0.20 | 0 / 0 | - |
| disk_full | 1 | pass | pass | - | - | - | 0.19 | 0 / 0 | - |
| dns_failure | 1 | pass | pass | - | - | - | 0.18 | 0 / 0 | - |
| expired_certificate | 1 | pass | pass | - | - | - | 0.19 | 0 / 0 | - |
| image_pull_backoff | 1 | pass | pass | - | - | - | 0.18 | 0 / 0 | - |
| no_endpoints | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | - |
| oom_killed | 1 | pass | pass | - | - | - | 0.22 | 0 / 0 | - |
| rate_limited_upstream | 1 | pass | pass | - | - | - | 0.19 | 0 / 0 | - |

## Failures

No failures in this set of runs.

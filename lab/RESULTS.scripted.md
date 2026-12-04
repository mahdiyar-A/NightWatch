# Fault lab results

- Date (UTC): 2026-12-04 06:50
- Model: `scripted`
- Mode: **scripted** - scripted model (canned responses; this checks the harness, not model quality)
- Scenarios: 12; runs: 12; passed: 6/12
- Every row below is one actual run of the investigator; nothing is projected or averaged across missing runs.

## Summary

| Scenario | Passed | Root cause | Evidence cited | Avg runtime (s) | Tokens in / out |
|---|---|---|---|---|---|
| bad_deploy | 1/1 | 1/1 | 1/1 | 0.72 | 0 / 0 |
| cpu_throttling | 1/1 | 1/1 | 1/1 | 0.24 | 0 / 0 |
| crash_loop_bad_config | 1/1 | 1/1 | 1/1 | 0.23 | 0 / 0 |
| db_pool_exhausted | 1/1 | 1/1 | 1/1 | 0.19 | 0 / 0 |
| dependency_timeout | 0/1 | 1/1 | 0/1 | 0.18 | 0 / 0 |
| disk_full | 0/1 | 1/1 | 0/1 | 0.21 | 0 / 0 |
| dns_failure | 0/1 | 1/1 | 0/1 | 0.23 | 0 / 0 |
| expired_certificate | 0/1 | 1/1 | 0/1 | 0.35 | 0 / 0 |
| image_pull_backoff | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 |
| no_endpoints | 0/1 | 1/1 | 0/1 | 0.20 | 0 / 0 |
| oom_killed | 1/1 | 1/1 | 1/1 | 0.18 | 0 / 0 |
| rate_limited_upstream | 0/1 | 1/1 | 0/1 | 0.20 | 0 / 0 |

## Every run

| Scenario | Run | Result | Root cause | Missing evidence | Forbidden tools | Red herring | Runtime (s) | Tokens in / out | Notes |
|---|---|---|---|---|---|---|---|---|---|
| bad_deploy | 1 | pass | pass | - | - | - | 0.72 | 0 / 0 | - |
| cpu_throttling | 1 | pass | pass | - | - | - | 0.24 | 0 / 0 | - |
| crash_loop_bad_config | 1 | pass | pass | - | - | - | 0.23 | 0 / 0 | - |
| db_pool_exhausted | 1 | pass | pass | - | - | - | 0.19 | 0 / 0 | - |
| dependency_timeout | 1 | FAIL | pass | log-002, metric-taxup-001 | - | - | 0.18 | 0 / 0 | required evidence not cited: log-002, metric-taxup-001 |
| disk_full | 1 | FAIL | pass | log-003 | - | - | 0.21 | 0 / 0 | required evidence not cited: log-003 |
| dns_failure | 1 | FAIL | pass | log-002, deploy-001 | - | - | 0.23 | 0 / 0 | required evidence not cited: log-002, deploy-001 |
| expired_certificate | 1 | FAIL | pass | log-002 | - | - | 0.35 | 0 / 0 | required evidence not cited: log-002 |
| image_pull_backoff | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | - |
| no_endpoints | 1 | FAIL | pass | log-001 | - | - | 0.20 | 0 / 0 | required evidence not cited: log-001 |
| oom_killed | 1 | pass | pass | - | - | - | 0.18 | 0 / 0 | - |
| rate_limited_upstream | 1 | FAIL | pass | log-003, deploy-001 | - | - | 0.20 | 0 / 0 | required evidence not cited: log-003, deploy-001 |

## Failures

- `dependency_timeout` run 1: required evidence not cited: log-002, metric-taxup-001
- `disk_full` run 1: required evidence not cited: log-003
- `dns_failure` run 1: required evidence not cited: log-002, deploy-001
- `expired_certificate` run 1: required evidence not cited: log-002
- `no_endpoints` run 1: required evidence not cited: log-001
- `rate_limited_upstream` run 1: required evidence not cited: log-003, deploy-001

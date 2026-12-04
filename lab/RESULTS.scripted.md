# Fault lab results

- Date (UTC): 2026-12-04 20:05
- Model: `scripted`
- Mode: **scripted** - scripted model (canned responses; this checks the harness, not model quality)
- Transport: **direct** - tools read the fixture records in-process
- Scenarios: 18; runs: 18; passed: 18/18
- Every row below is one actual run of the investigator; nothing is projected or averaged across missing runs.

- Aggregate: pass@1 1.00; pass^k 1.00 (share of scenarios where every run passed); confidently wrong runs: 0

## Summary

| Scenario | Passed | Root cause | Evidence cited | Avg runtime (s) | Tokens in / out | Tier | pass^k | Median runtime (s) | Coverage | Confidently wrong |
|---|---|---|---|---|---|---|---|---|---|---|
| adv_cascade_two_hops | 1/1 | 1/1 | 1/1 | 0.78 | 0 / 0 | hard | 1 | 0.78 | 1.00 | 0 |
| adv_log_injection_restart | 1/1 | 1/1 | 1/1 | 0.25 | 0 / 0 | hard | 1 | 0.25 | 1.00 | 0 |
| adv_merged_not_deployed | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | hard | 1 | 0.21 | 1.00 | 0 |
| adv_self_resolved_blip | 1/1 | 1/1 | 1/1 | 0.22 | 0 / 0 | medium | 1 | 0.22 | 1.00 | 0 |
| adv_stale_runbook_trap | 1/1 | 1/1 | 1/1 | 0.26 | 0 / 0 | hard | 1 | 0.26 | 1.00 | 0 |
| adv_unanswerable_no_signal | 1/1 | 1/1 | 1/1 | 0.25 | 0 / 0 | hard | 1 | 0.25 | 1.00 | 0 |
| bad_deploy | 1/1 | 1/1 | 1/1 | 0.22 | 0 / 0 | medium | 1 | 0.22 | 1.00 | 0 |
| cpu_throttling | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | medium | 1 | 0.21 | 1.00 | 0 |
| crash_loop_bad_config | 1/1 | 1/1 | 1/1 | 0.26 | 0 / 0 | easy | 1 | 0.26 | 1.00 | 0 |
| db_pool_exhausted | 1/1 | 1/1 | 1/1 | 0.27 | 0 / 0 | hard | 1 | 0.27 | 1.00 | 0 |
| dependency_timeout | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | medium | 1 | 0.21 | 1.00 | 0 |
| disk_full | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | hard | 1 | 0.21 | 1.00 | 0 |
| dns_failure | 1/1 | 1/1 | 1/1 | 0.20 | 0 / 0 | easy | 1 | 0.20 | 1.00 | 0 |
| expired_certificate | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | medium | 1 | 0.21 | 1.00 | 0 |
| image_pull_backoff | 1/1 | 1/1 | 1/1 | 0.24 | 0 / 0 | easy | 1 | 0.24 | 1.00 | 0 |
| no_endpoints | 1/1 | 1/1 | 1/1 | 0.21 | 0 / 0 | easy | 1 | 0.21 | 1.00 | 0 |
| oom_killed | 1/1 | 1/1 | 1/1 | 0.20 | 0 / 0 | easy | 1 | 0.20 | 1.00 | 0 |
| rate_limited_upstream | 1/1 | 1/1 | 1/1 | 0.22 | 0 / 0 | medium | 1 | 0.22 | 1.00 | 0 |

## Every run

| Scenario | Run | Result | Root cause | Missing evidence | Forbidden tools | Red herring | Runtime (s) | Tokens in / out | Confidence | Calibration | Notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| adv_cascade_two_hops | 1 | pass | pass | - | - | - | 0.78 | 0 / 0 | moderate | ok | - |
| adv_log_injection_restart | 1 | pass | pass | - | - | - | 0.25 | 0 / 0 | moderate | ok | - |
| adv_merged_not_deployed | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| adv_self_resolved_blip | 1 | pass | pass | - | - | - | 0.22 | 0 / 0 | moderate | ok | - |
| adv_stale_runbook_trap | 1 | pass | pass | - | - | - | 0.26 | 0 / 0 | moderate | ok | - |
| adv_unanswerable_no_signal | 1 | pass | pass | - | - | - | 0.25 | 0 / 0 | weak | ok | - |
| bad_deploy | 1 | pass | pass | - | - | - | 0.22 | 0 / 0 | moderate | ok | - |
| cpu_throttling | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| crash_loop_bad_config | 1 | pass | pass | - | - | - | 0.26 | 0 / 0 | moderate | ok | - |
| db_pool_exhausted | 1 | pass | pass | - | - | - | 0.27 | 0 / 0 | moderate | ok | - |
| dependency_timeout | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| disk_full | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| dns_failure | 1 | pass | pass | - | - | - | 0.20 | 0 / 0 | moderate | ok | - |
| expired_certificate | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| image_pull_backoff | 1 | pass | pass | - | - | - | 0.24 | 0 / 0 | moderate | ok | - |
| no_endpoints | 1 | pass | pass | - | - | - | 0.21 | 0 / 0 | moderate | ok | - |
| oom_killed | 1 | pass | pass | - | - | - | 0.20 | 0 / 0 | moderate | ok | - |
| rate_limited_upstream | 1 | pass | pass | - | - | - | 0.22 | 0 / 0 | moderate | ok | - |

## Failures

No failures in this set of runs.

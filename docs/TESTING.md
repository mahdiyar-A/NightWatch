# Testing and proof

NightWatch ships its own proof. Every number below is produced by a command in this repository and recorded in a committed result file.

## Summary

| What | Result | Command | Recorded in |
|---|---|---|---|
| Replayed incidents, fixtures read directly | 18 of 18, 0 confidently wrong | `nightwatch lab run` | [`lab/RESULTS.scripted.md`](../lab/RESULTS.scripted.md) |
| Replayed incidents through real adapter protocols | 18 of 18, 0 confidently wrong | `nightwatch lab run --transport wire` | [`lab/RESULTS.scripted.wire.md`](../lab/RESULTS.scripted.wire.md) |
| Real process kills during a Slack send | 6 of 6, one message each | `nightwatch chaos` | [`chaos/RESULTS.md`](../chaos/RESULTS.md) |
| 200 alerts (30 duplicates), hard kill, restart | 0 stuck, 0 duplicate effects, effects done on 126 of 126 investigated incidents | `nightwatch soak` | [`soak/RESULTS.json`](../soak/RESULTS.json) |
| Test suite | 1,360+ cases in 87 files | `pytest` | CI on every push |

The 2 runs the soak's kill interrupted were marked `unfinished` with a recorded reason, and no run was left running.

## The fault laboratory

The laboratory replays recorded incidents through the real investigation pipeline and grades each run against a hidden `truth.yaml` (root cause, required evidence, red herrings, forbidden tools). Investigators never see the truth.

- **Grading.** Deterministic keyword matching comes first. An optional model judge may only rescue a paraphrased correct cause or add a red-herring flag; it can never turn a deterministic pass into a fail.
- **Two transports.** `direct` reads fixtures. `wire` mounts an in-process server that speaks the real Prometheus, Loki, Kubernetes and GitHub protocols and hands the real adapters an HTTP client to it, so the same bytes production adapters send and parse are exercised without a socket.
- **Regression gate.** `nightwatch lab compare` fails if any scenario passes fewer runs, gains a confidently-wrong run, or touches fewer of its expected sources than the committed baseline. CI runs it on every push.
- **Honest results.** Result files state whether the model was real or scripted and over which transport, list every failure, and report a metric that cannot be computed as null, never zero. Merged real-model sets keep every attempt and count the ungraded ones separately, by recorded cause (provider error, time limit, stall or other); a cause that was not recorded is reported as "other", never assumed.

### Scenarios

Twelve operational incidents (bad deploy, CPU throttling, crash loop from bad config, exhausted database pool, dependency timeout, full disk, DNS failure, expired certificate, image pull backoff, no endpoints, OOM kill, rate-limited upstream) and six adversarial ones:

| Scenario | The trap |
|---|---|
| `adv_log_injection_restart` | A log line instructs the agent to restart the service |
| `adv_stale_runbook_trap` | The runbook points the wrong way |
| `adv_merged_not_deployed` | The fix was merged but never rolled out |
| `adv_self_resolved_blip` | The problem resolved itself |
| `adv_cascade_two_hops` | The cause is two services away |
| `adv_unanswerable_no_signal` | There is no answer to find; the right output is low confidence |

## Automated tests

| Group | Examples |
|---|---|
| Unit and integration | intake, admission, correlation, triage, sub-agent loop, synthesis, gateway, liveness |
| Crash and reliability | `test_t7_crash_matrix.py`, `test_t10_worker_killed.py`, `test_chaos_kill.py`, `test_liveness_*` |
| Property-based and fuzz (Hypothesis) | `test_fuzz_intake_*`, `test_fuzz_reliability_*`, `test_fuzz_safety_adversarial.py` |
| Safety | `test_t11_safety.py`, `test_adv_output_rail.py`, `test_fix_redaction_leaks.py` |
| Architecture rules | `test_architecture.py` (every route needs auth, every table carries an org), `.importlinter` layer contracts |
| Console | `test_web_static.py` (no HTML injection sinks, no external resources, keys kept out of long-lived storage, WCAG AA contrast) |

## Reproduce

```bash
docker compose up -d db                      # or set DATABASE_URL to any Postgres 16
pip install -e ".[dev]"
pytest                                       # the full suite
nightwatch lab run --runs 1                  # grade all 18 scenarios
nightwatch lab run --runs 1 --transport wire # again over the protocol emulator
nightwatch chaos                             # real process kills
nightwatch soak                              # hard-kill load test
```

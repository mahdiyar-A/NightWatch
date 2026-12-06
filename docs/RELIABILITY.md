# Reliability and the effect ledger

## Exactly-once effects

An action that touches the outside world (a Slack post, a ticket comment, a pull request) is the one place an automated responder can do real damage, and the place retries are most dangerous: a retry after a lost reply posts twice, while a refusal to retry posts never. NightWatch models every outward action as a state machine with **three independent axes** so that "may we?", "did we try?" and "what actually happened?" can never be confused.

![The effect ledger](img/effect-ledger.svg)

| Axis | States |
|---|---|
| Permission | `pending` -> `authorized` -> `expired` or `revoked` |
| Dispatch | `not_started` -> `started` -> `completed` |
| Outcome | `unobserved`, `accepted`, `succeeded`, `rejected`, `unknown` |

### One message per report

The delivery id is derived from the run, the effect kind and the incident, with no clock and no randomness, so a retry, a restarted worker and a second replica all arrive at the same id for the same report. The rule that follows: **each report is sent once**. The first investigation posts its report once. When a person presses *Continue*, the continuation is a new run that writes a new report, and that report is posted once too. Recovery, backfill and reconciliation never post a report again (`tests/test_integration_flow.py::test_continuation_posts_its_new_report_once`).

### The protocol for every attempt

1. Lock the row; refuse if the outcome is `unknown` (never auto-retry a write we cannot see).
2. Re-verify permission right now, since it may have been revoked or expired while queued.
3. **Commit** `dispatch = started` before any network call.
4. Probe the service: did this delivery already land?
5. Write, carrying the delivery id.
6. Record the receipt and the outcome.

Every provider call has a hard 30-second deadline. An attempt is declared crashed only after 120 seconds without an outcome, so a live call always finishes (or times out as `unknown`) before a recoverer can take its row.

An ambiguous result is never guessed. It becomes `unknown` and waits for a person. Retry behavior is data per effect kind (`effects/policy.py`): a write may be idempotent by construction, carry a delivery key the service can be queried for, or be refused outright.

### Proof

- **Crash points are named and injectable** (`effects/crash.py`). A simulated crash derives from the process-level exception type so no error handler can swallow it, and a restart is a fresh executor on the same database. A crash matrix kills the process at each point.
- **Real process kills.** `nightwatch chaos` terminates a live worker while a Slack post is in flight against a Slack-compatible server whose messages live in Postgres, so they outlive the worker. A trial passes only if exactly one message exists and the ledger says `succeeded`. Recorded in [`chaos/RESULTS.md`](../chaos/RESULTS.md).
- **Fakes that never dedupe.** The in-memory services behave like the real ones: calling a write twice lands it twice. That is exactly what the executor must prevent.

## Liveness

| Mechanism | What it does |
|---|---|
| Heartbeat thread | Runs on its own OS thread with its own blocking connection, so a wedged event loop cannot silence it |
| Progress tracker and watchdog | A run is stalled only when it is past every deadline: the idle window and each active bound. A stall becomes a cancel, a failed cancel becomes a deliberate silence |
| Sweeper | Reclaims runs whose worker is gone, using the database clock so process clock skew cannot make a healthy run look dead |
| Continuation | A human may ask to pick up an unfinished investigation. Never automatic, capped per incident, claimed atomically |

Every stop reason is written as data (`runs.stop_reason`, `incidents.unfinished_reason`) at the moment it happens, never inferred later from timestamps.

## Admission control and floods

- Three budgets: concurrent runs, starts per five minutes, starts per hour.
- Checked under a per-organization advisory lock, on the database clock.
- A blocked organization costs one cheap count query, not a queue scan.
- Waiting incidents carry the reason they wait, and the console shows it.
- Duplicates are ignored, and the queue drains in severity order.

## Failure of the model

Wall-clock limits and per-call bounds, a partial report with a recorded reason, a single-generalist fallback plan, per-model request pacing so free-tier limits cause queueing instead of error storms, and a tier fallback chain across providers.

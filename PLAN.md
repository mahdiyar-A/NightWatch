# NightWatch build plan

Target: Zyrelyx Global AI Hackathon, submission deadline Dec 7 2026 00:00 EST.
Rubric: Architecture & depth 35 · Innovation 25 · Utility & scalability 25 · Execution & demo 15.
Rules that shape the work: original sprint code, third parties credited, no fabricated results.

## How the rubric maps to what we build
- Architecture (35): ten isolated mechanisms, plain code for every cap/filter/retry, model only for judgment; Postgres-only state; journal.
- Innovation (25): crash-safe effect ledger (three state axes, outcome UNKNOWN, reconcile-before-retry) + crash-injection matrix + published fault lab with failures.
- Utility (25): alert flood handling, dedupe, correlation, bounded cost, redaction; realistic messy fixtures.
- Execution/demo (15): live deploy with a one-page console that replays a lab alert, `DEMO.md` 5-minute script, README ≤ 2 pages, ARCHITECTURE.md.

## Milestones (each ends with passing tests and a commit)
| M | Scope | Tests |
|---|-------|-------|
| M1 | schema, config, journal, fixture provider, LLM interface, fake model | smoke |
| M2 | intake, admission, drain (P1) | T1 |
| M3 | roles, sub-agent loop, findings validator, loop guard (P4, P5) | T4 T5 T6 |
| M4 | triage, dispatcher, synthesis (P3, P6), first lab scenarios | T3 T8 |
| M5 | gateway + safety + redaction (P7, P9) | T9 T11 |
| M6 | liveness, sweeper, continuation (P8) | T10 |
| M7 | effect ledger + reconcilers (P10) | T7 |
| M8 | correlation + recurrence (P2), full lab, docs, demo | T2 T12 |
| Integration | orchestrator, API, console page, CLI, deploy | end-to-end |

## Parallel work after M1 (disjoint directories, no shared files)
A intake/admission/correlation · B gateway+safety · C agents/triage/synthesis · D liveness · E effects · F lab+fixtures.
Integration (orchestrator, API, console, deploy, docs) is done after they land.

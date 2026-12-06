# Agent design

NightWatch treats a language model as a powerful but unreliable component and builds a harness around it. The rule stated throughout the code: **the model proposes, deterministic code disposes.**

## The investigators

Roles are markdown files with structured front-matter in [`nightwatch/roles`](../nightwatch/roles). A malformed file is skipped with a warning and never takes the registry down, so one typo cannot leave the system without investigators.

| Role | Looks at |
|---|---|
| Signal analyst | Metrics and logs |
| Change analyst | Deploys, config changes and commits in the window |
| State inspector | Live workload and cluster state |
| Runbook reader | Your runbooks |
| History reader | Remembered root causes of past incidents |
| Generalist | Anything; the always-safe fallback, capped per run |

An investigator's tool set is the **intersection** of its role's capability tags and the gateway's read-only tool specifications, plus exactly one terminal tool, `submit_findings`. A deliberate mutating test tool exists solely to prove that no investigator can reach it.

## Orchestration

`triage` -> parallel investigators -> `synthesis` -> at most one more wave -> `verification` -> report.

- **Plan.** The model proposes a typed plan; pure-function filters bound it and record what each filter dropped. Any failure falls back to a single generalist.
- **Wave.** Investigators run concurrently, each with a turn limit and a wall-clock limit.
- **Synthesis.** Reads stored findings from the database and decides whether another wave is worth it.
- **Verification.** A deterministic timeline check plus an isolated skeptic (below).
- **Failure.** Any stage error ends the run with a partial report built from stored findings and a recorded `unfinished_reason`.

## Context engineering

- **Findings contract.** One document per investigator: YAML front-matter plus four sections. A deterministic validator checks it and returns the exact error text, letting the model correct itself a bounded number of times. Run and incident ids are injected by the runtime and never appear in the model-facing template.
- **Persistence over memory.** Synthesis reads the database, so a restarted run synthesizes from exactly what was stored.
- **Bounded tool output.** Redaction first, then a size cap. Oversized output is condensed by a cheap model that only sees redacted text, memoized by content hash.
- **Run-scoped cache.** Keyed by tool and canonical arguments. Every cache error is a miss; the cache is an optimization, never a dependency.
- **Untrusted-text fencing.** Alert text, log lines and memory notes are wrapped as data, and closing-tag look-alikes are neutralized so a fence cannot be broken out of.
- **Loop guard.** Pure code detects a tool that keeps returning nothing and escalates from a nudge to a hard stop. It wraps a copy of the output, so the audited original is untouched.

## Computed confidence

The synthesis schema deliberately has **no confidence field**. Hypothesis strength and overall confidence are derived in code from stored finding strengths, independent corroboration and analyzer agreement. Citations must exist in stored findings or they are rejected.

## Deterministic analyzers

Eleven analyzers run plain code over the records the investigators actually saw and emit typed signals with the record ids that prove them: OOM kills, crash loops, image pull failures, services without endpoints, expired certificates, DNS failures, dependency timeouts, upstream rate limits, full disks, CPU throttling, and exhausted connection pools. Code, not the model, checks whether the leading hypothesis agrees with them.

## Verification

- **Timeline verifier.** Does the leading hypothesis survive simple facts about its own citations? A change that happened after the alert fired, or after the first cited error, is flagged.
- **Skeptic.** An isolated read-only agent whose only job is to refute the leading hypothesis. It sees the alert, the hypothesis and the cited record ids, and never the other investigators' reasoning, so it cannot simply agree with them. Its verdict can only lower confidence.

## Recurrence

A separate small read-only agent decides whether an incident has the same root cause as an older one. Code validates that the named incident exists, is older and belongs to the same organization, so the model cannot invent a link.

## Memory

Distilled root causes of past investigations are searchable through a read-only tool that says plainly a past cause is a **hypothesis to test, not an answer**. Acknowledging a report raises a memory's trust, marking it wrong demotes it so it is never returned again, and trust decays with age. Memory text is sanitized on the way in and on the way out.

## Model routing

A capability-aware router assigns jobs by tier: **light** (summaries, the safety judge), **standard** (tool-using investigation, triage) and **heavy** (cross-evidence synthesis). Each profile declares the highest tier it is trusted with, a startup probe caps any model that cannot do forced tool calling, requests are paced per model, and equal-capability models are tried cheapest first with the rest as the fallback chain. The same harness runs on Anthropic models and on any OpenAI-compatible endpoint (Gemini, Groq, OpenRouter, Ollama, vLLM). Every call is metered for tokens. The fleet is defined in [`models.yaml`](../models.yaml).

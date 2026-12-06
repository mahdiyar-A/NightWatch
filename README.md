<div align="center">

<img src="docs/img/icon.png" width="88" height="88" alt="NightWatch logo" />

# NightWatch

**Wake up to the why.**

An autonomous team of AI agents that investigates your production incidents, proves its answer, and tells your team, exactly once.

[![CI](https://github.com/mahdiyar-A/NightWatch/actions/workflows/ci.yml/badge.svg)](https://github.com/mahdiyar-A/NightWatch/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/postgres-transactional%20core-4169E1?logo=postgresql&logoColor=white)
![Autonomous agents](https://img.shields.io/badge/agents-6%20parallel%20roles-ff8a1f)
![Tests](https://img.shields.io/badge/tests-1%2C360%2B-2ea44f)
![Incident types](https://img.shields.io/badge/incident%20types-18-8a2be2)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

### [Open the live demo](https://nightwatch-p3tv.onrender.com)  ·  [Watch the 4-minute video](https://www.youtube.com/watch?v=kPDkZ5_WUyM)  ·  [Devpost](https://devpost.com/software/nightwatch-wake-up-to-the-why)

[The idea](#the-idea) · [How it works](#how-it-works) · [Proof](#proof-not-promises) · [See it](#see-it) · [Tech stack](#tech-stack) · [Run it](#run-it-yourself) · [Evaluation guide](docs/EVALUATION.md) · [Docs](#more)

Try the guided Tour on the live demo. No sign-up, no setup. It runs on a free server that sleeps when nobody is using it, so the first visit can take about a minute to load.

<br />

<img src="docs/img/nightwatch-hero.png" alt="NightWatch: wake up to the why. A root-cause report with proof, ruled-out causes and confidence, a message sent to the on-call channel, and the investigation rounds timeline, over a faint 2 a.m. terminal" width="100%" />

</div>

---

## The problem

Production does not break at a convenient hour. When it does, the first hour is the same every time: someone is paged, opens a laptop, and starts switching between the metrics dashboard, the log search, the deploy history, a cluster shell, the runbook and a chat thread, trying to work out *why*.

That hour is expensive, and it is common:

- More than 90% of mid-size and large enterprises say one hour of downtime costs over **$300,000**, and 41% put it between **$1 million and $5 million** ([ITIC, 2024 Hourly Cost of Downtime survey](https://itic-corp.com/itic-2024-hourly-cost-of-downtime-report/)).
- **57%** of organizations say their most recent major outage cost more than $100,000, and 1 in 5 say more than $1 million ([Uptime Institute, Annual Outage Analysis](https://uptimeinstitute.com/about-ui/press-releases/uptime-announces-annual-outage-analysis-report-2026)).

The fix is rarely the hard part. Finding the cause is: under pressure, half asleep, with forty alerts firing about one problem, and with a runbook that may be out of date.

Handing that job to an AI agent adds new risks of its own. It can be confidently wrong. It can be steered by text hidden in a log line. And the moment it can act, a lost network reply can make it post twice, or never.

## The idea

Run an outage the way a strong on-call team runs one, and hold the AI to a higher standard than a person would hold themselves to at 2 a.m.

- **A team, not a chatbot.** Instead of one model staring at everything, specialists split the case: one reads signals, one reads what shipped, one inspects live state, one checks the runbook, one remembers past incidents. They work at the same time and hand their findings to a lead who writes the answer.
- **Show the work.** An answer without evidence is a rumor. Every claim in a NightWatch report points to the log line, metric or change behind it, and every cause it dropped stays on the page with the reason.
- **Doubt on purpose.** Before you see the answer, a separate agent that never saw the team's reasoning tries to break it. It can make NightWatch less sure, never more.
- **Confidence you can check.** The model never gets to say how sure it is. The number is worked out from the evidence, so a confident tone cannot buy a high score.
- **Treat sending like money.** Telling a channel the wrong thing twice at 3 a.m. erodes trust fast. Every outward message is recorded like a payment: authorized, sent, confirmed, and never repeated after a crash.
- **Prove it before you trust it.** A built-in lab replays real failure patterns, including traps, and grades the answers against sealed truth files. New components can run in shadow mode, watched but not acting, until the numbers say they are ready.

## What NightWatch does for you

- **Takes the first hour off a human.** An alert arrives and a coordinated team of AI investigators goes to work at once: one on logs and metrics, one on what changed and shipped, one on live workload state, one on your runbooks, one on past incidents.
- **Gives you the why, not a guess.** The report names the root cause, rates its own confidence, and links every claim to the exact log line, metric or change that supports it.
- **Shows what it ruled out.** Dead ends stay on the page, struck through, with the reason each was dropped, so nobody chases them twice.
- **Handles the flood.** Duplicates are ignored, related alerts fold into a single case (scored by service topology, time and similarity), and a budgeted queue keeps one outage from starving the rest.
- **Tells your team once.** The finding reaches Slack and your ticket exactly once, even if the server is killed in the middle of sending.
- **Covers up to 18 kinds of incident,** from bad deploys and out-of-memory kills to expired certificates, DNS failures and exhausted connection pools, including the traps real outages set: a stale runbook, a fix that was merged but never deployed, a blip that resolved itself.

<div align="center">
<img src="docs/img/investigators.png" alt="Investigators working a case in parallel rounds" width="420" />
<img src="docs/img/report.png" alt="A report with root cause, confidence and ruled-out leads" width="420" />
</div>

## How it works

1. **An alert arrives** by webhook from Alertmanager, Grafana, PagerDuty, Datadog or plain JSON. It is normalized, deduplicated and correlated into a case, then admitted through the budgeted queue.
2. **Investigators fan out.** Triage plans the work, and the role-scoped agents read the logs, pull the metrics, check every deploy in the window and inspect live state, round after round.
3. **The case is synthesized and challenged.** Findings are stored, synthesis builds the report, deterministic analyzers cross-check it, and the skeptic tries to refute it.
4. **You get the report.** Cause, computed confidence, ruled-out leads and evidence, in the console and in Slack.
5. **Actions happen once.** Held messages wait for approval, and each send is recorded in the effect ledger until its outcome is certain.

<div align="center">
<img src="docs/img/flow.svg" alt="From page to proof: alert, triage, six investigators in parallel, synthesis, skeptic, report sent exactly once" width="100%" />
</div>

The full system diagram, the six planes and the data model are in [Architecture](docs/ARCHITECTURE.md).

## Under the hood

### An autonomous agent system you can trust

NightWatch is built as an agent runtime first and an interface second. The agents act on their own; the architecture is what makes that safe to switch on.

- **Multi-agent orchestration.** Six role-scoped investigators run in parallel under a deterministic dispatcher: triage, parallel wave, synthesis, at most one follow-up wave, verification, report. Every stage is wrapped so the caller always receives a report, even if a stage fails.
- **The model proposes, deterministic code disposes.** Plans are bounded by pure-function filters. Confidence is computed from evidence in code, never declared by the model. Citations that do not exist are rejected.
- **Tool calling with structured outputs.** Every investigator ends with a validated findings document and gets the validator's exact error text back to correct itself a bounded number of times.
- **A second, isolated agent argues against the answer.** The skeptic sees only the alert, the leading hypothesis and its cited records, and can only lower confidence.
- **Failure is a designed state.** Per-model rate pacing, a tier fallback chain across providers, wall-clock limits, a heartbeat watchdog on its own thread, and a sweeper that reclaims runs from dead workers. A run that cannot finish produces a partial report with a recorded reason.
- **Memory that earns trust.** Past root causes are searchable as hypotheses to test, never as answers, and their trust moves with human feedback.

### Safe by construction

- **Read-only, enforced.** Investigators receive only the intersection of their role's capabilities and the gateway's read-only tools. Mutating tools are unreachable, and a deliberate test target proves it.
- **Every tool call passes one gateway.** Safety, cache, execution, redaction, size cap and journal, in that order. The layers that guard what goes in or out fail closed: a safety error blocks the call, and a redaction error withholds the output. The helpers that only save work (the cache, the stale-run guard) fail open, so a hiccup costs time, never safety.
- **Untrusted text stays data.** Alert titles, log lines, tickets and runbooks are fenced, screened for injection and never obeyed.
- **Exactly-once actions.** Every outward action is a state machine with three independent axes: permission, dispatch and outcome. After a lost reply NightWatch looks up what landed before it retries, and an ambiguous result waits for a human instead of being guessed.
- **An audit trail nobody can rewrite.** The run journal rejects edits and deletes at the database level.
- **It proves itself.** A fault laboratory replays recorded incidents through the real pipeline and grades them against hidden truth files.

### Responsible AI by design

- **AI where judgment helps, rules where certainty matters.** Caps, filters, retries, confidence and permissions are plain code.
- **People have the final say.** Outward posts can wait for a human authorization and an explicit confirm.
- **Secrets never reach a model.** Redaction is deterministic, with no model in the loop.
- **When it cannot know, it says so.** An unanswerable incident produces a weak-confidence report, not an invention.
- **Every number is labeled.** Results state whether the model was scripted or real, and failures are published.

## Proof, not promises

| What was measured | Result | Where it is recorded |
|---|---|---|
| Replayed incidents, direct and through real adapter protocols | **18 of 18**, 0 confidently wrong | [`lab/`](lab) |
| Real process kills during a Slack send | **6 of 6**, exactly one message each | [`chaos/RESULTS.md`](chaos/RESULTS.md) |
| 200 alerts and a hard kill, then restart | **0** stuck, **0** duplicate effects, effects completed on **126 of 126** investigated incidents | [`soak/RESULTS.json`](soak/RESULTS.json) |
| Automated tests | **1,360+** cases across 87 files, including property-based and fuzz suites | [`tests/`](tests) |

Replay results use recorded model responses, which exercises the full pipeline, tools, gateway, ledger and grader. The laboratory also has a real-model mode that records every attempt and counts the ones that never reached grading separately, by their recorded cause. Details: [docs/TESTING.md](docs/TESTING.md).

<div align="center">
<img src="docs/img/lost-reply.png" alt="A lost Slack reply still means one message" width="420" />
<img src="docs/img/hard-kill.png" alt="200 alerts and a hard kill, nothing lost" width="420" />
</div>

## See it

<table>
<tr>
<td width="33%"><img src="docs/img/ruled-out.png" alt="Ruled-out causes, struck through with the reason each was dropped" /></td>
<td width="33%"><img src="docs/img/approval.png" alt="A held Slack message waiting for a person to authorize and confirm it" /></td>
<td width="33%"><img src="docs/img/phone.png" alt="The console on a phone: the answer first, the rounds, and one-tap approval" /></td>
</tr>
<tr>
<td align="center"><b>What it ruled out</b></td>
<td align="center"><b>Nothing sent without a yes</b></td>
<td align="center"><b>Readable on a phone</b></td>
</tr>
</table>

## Tech stack

| Layer | Built with |
|---|---|
| Service | Python 3.12, FastAPI, Uvicorn, Pydantic, asyncio |
| State, queue, locks and ledger | PostgreSQL through asyncpg, with psycopg for the heartbeat thread |
| Models | Anthropic and any OpenAI-compatible endpoint (Gemini, Groq, OpenRouter, Ollama, vLLM), behind a tier-aware router |
| Agent tools | A read-only tool gateway, a Model Context Protocol server, bashlex for shell parsing, BM25 runbook search |
| Data sources | Prometheus, Loki, Kubernetes, GitHub, AWS (boto3), Datadog, PagerDuty |
| Outputs | Slack Web API and ticket comments |
| Console | Plain JavaScript modules and CSS, no framework, no build step |
| Observability | OpenTelemetry traces, Prometheus metrics |
| Quality | pytest, Hypothesis, import-linter layer contracts, GitHub Actions |
| Shipping | Docker, Docker Compose, Render blueprint, Google Cloud VM script |

## Run it yourself

```bash
docker compose up --build
```

Then open <http://localhost:8080> and use the **Tour** tab. The default mode is a labeled scripted model, so no keys are needed. To run with real models, copy `.env.example` to `.env`, set `NIGHTWATCH_API_KEY` and a provider key, and set `LLM_PROVIDER`.

From source (Python 3.12+ and Postgres, or use the built-in dev cluster):

```bash
pip install -e ".[dev]"
nightwatch serve              # the service and console
nightwatch replay bad_deploy  # replay a recorded incident
nightwatch flood 40           # send 40 alerts at once
nightwatch lab run            # grade all 18 scenarios
nightwatch chaos              # kill a worker mid-send, count messages
nightwatch soak               # 200 alerts, hard kill, restart
pytest                        # the full test suite
```

To host it, [`render.yaml`](render.yaml) is a one-click Render blueprint (the live demo runs on it, with a free Neon database), and [`deploy/gcp`](deploy/gcp) sets it up on a small Google Cloud VM.

## Where to look

| If you want to see | Start here |
|---|---|
| How it is built | [Architecture](docs/ARCHITECTURE.md), [Agents](docs/AGENTS.md), [Safety](docs/SAFETY.md), [Reliability](docs/RELIABILITY.md) |
| What makes it different | [Why it is different](docs/EVALUATION.md#innovation) and the adversarial scenarios in [`fixtures/adv_*`](fixtures) |
| How it fits a real team | [Integrations and deployment](docs/EVALUATION.md#utility) and [Configuration](docs/CONFIGURATION.md) |
| It running | The [video](https://www.youtube.com/watch?v=kPDkZ5_WUyM), the live [Tour](https://nightwatch-p3tv.onrender.com), and the [3-minute evaluation path](docs/DEMO.md) |

## Repository map

| Path | What lives there |
|---|---|
| [`nightwatch/`](nightwatch) | The service: intake, admission, correlation, agents, dispatch, synthesis, verification, gateway, safety, effects, liveness, memory, adapters, console |
| [`tests/`](tests) | 87 test files: unit, integration, property-based, fuzz, crash matrix, architecture rules |
| [`fixtures/`](fixtures) | 18 replayable incident scenarios, 6 of them adversarial |
| [`lab/`](lab), [`chaos/`](chaos), [`soak/`](soak) | Recorded proof runs and the regression baselines |
| [`runbooks/`](runbooks) | Sample runbooks the investigators search |
| [`deploy/`](deploy) | Deployment scripts for Google Cloud |
| [`docs/`](docs) | Architecture and design documents |
| `Dockerfile`, `docker-compose*.yml`, `render.yaml` | Container image, local and production stacks, one-click Render blueprint |
| `models.yaml`, `.env.example` | The model fleet and every setting, annotated |

## Scope

NightWatch investigates and reports. It reads your systems with least-privilege credentials, and it never changes them: the only things it writes are the Slack message and ticket comment it is authorized to send.

## More

[Architecture](docs/ARCHITECTURE.md) · [Agent design](docs/AGENTS.md) · [Safety](docs/SAFETY.md) · [Reliability and the effect ledger](docs/RELIABILITY.md) · [Testing and proof](docs/TESTING.md) · [Demo guide](docs/DEMO.md) · [Evaluation guide](docs/EVALUATION.md) · [Configuration](docs/CONFIGURATION.md) · [Design decisions](docs/DECISIONS.md) · [Third-party credits](docs/THIRD_PARTY.md)

---

<div align="center">
Built by <a href="https://github.com/mahdiyar-A">Mahdiyar Ashrafioun</a>. Released under the <a href="LICENSE">MIT License</a>.
</div>

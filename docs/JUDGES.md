# For judges

The hackathon asks for AI agents, multi-agent orchestration and autonomous SaaS that is inspectable, reliable and usable. This page maps each part of the published rubric to evidence in the repository.

## At a glance

| | |
|---|---|
| What it is | An autonomous incident-investigation platform: parallel AI investigators, a crash-proof action ledger and a built-in fault laboratory |
| Video | <https://www.youtube.com/watch?v=kPDkZ5_WUyM> (4:04) |
| Live system | <https://easily-maple-warnings-peace.trycloudflare.com> (open the **Tour** tab) |
| Source | About 15,800 lines of Python in 21 subsystem packages, 87 test files |
| Fast path | [Three-minute evaluation](DEMO.md) |

## Technical architecture and engineering depth (35%)

| Rubric language | Evidence |
|---|---|
| System design quality | [Architecture](ARCHITECTURE.md): six planes over a single transactional core |
| Effective orchestration of AI models, APIs and data layers | [Agents](AGENTS.md): triage, parallel investigators, synthesis, verification; a tier-aware model router; eight read-only data-source adapters |
| Code cleanliness and modularity | 21 packages with enforced layer contracts (`.importlinter`), architecture tests in `tests/test_architecture.py` |
| Error handling | [Reliability](RELIABILITY.md): partial reports with recorded reasons, fallback plans, tier fallback, rate pacing |
| Production readiness | Heartbeat and watchdog, database-clock sweeper, admission budgets, OpenTelemetry traces, Prometheus metrics, Docker image with health check, CI with a regression gate |

## Innovation and originality (25%) <a id="innovation"></a>

| Differentiator from a generic wrapper | Evidence |
|---|---|
| Ruled-out reasoning is a first-class output | Report section, struck through in the console |
| Effect ledger with three independent axes and look-before-retry | [Reliability](RELIABILITY.md), `chaos/RESULTS.md` |
| Confidence is computed in code, not declared by the model | `synthesis/report.py`, [Agents](AGENTS.md) |
| An isolated skeptic that can only lower confidence | `verify/skeptic.py` |
| Adversarial self-test shipped as a product feature | [Testing](TESTING.md): six adversarial scenarios, graded |
| Memory whose trust moves with human feedback | `memory/feedback.py` |
| Shadow modes: measure a component before trusting it | [Architecture](ARCHITECTURE.md#modes-measure-before-you-trust) |

## Real-world utility and scalability (25%) <a id="utility"></a>

- **Fits existing workflows.** Alertmanager, Grafana, PagerDuty, Datadog and plain-JSON webhooks in; Slack and ticket comments out; eight read-only data sources (Prometheus, Loki, Kubernetes, GitHub and GitHub Issues, AWS, Datadog, PagerDuty) plus runbooks.
- **Safe to hand credentials to.** Read-only by construction with least-privilege access generated from its own allowlist. See [Safety](SAFETY.md).
- **Behaves under realistic load.** Flood handling, dedupe, correlation and budgeted admission. 200 alerts and a hard kill leave nothing stuck ([soak results](../soak/RESULTS.json)).
- **Cost-aware.** Tiered model routing keeps heavy models for synthesis, and the system runs on free-tier and open-weight models.
- **Simple to deploy.** One container plus Postgres. State, queue, locks and the ledger live in the database, so a second instance is safe to run.

## Execution and demo clarity (15%)

- A live deployment with a guided Tour that runs the real pipeline.
- A 4-minute video covering the problem, the guided demo, the proof and a live incident.
- Documentation in this folder, with every number reproducible by a command ([Testing](TESTING.md)).

## How the results were produced

Replay results use recorded model responses, which exercises the full pipeline, tools, gateway, ledger and grader. Each result file states what ran. The laboratory also has a real-model mode that records every attempt and separates provider failures from graded failures. No number in this repository is projected or hand-entered.

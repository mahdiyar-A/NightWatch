# Architecture

NightWatch is a single service organized as six cooperating planes over one transactional core. PostgreSQL is the only stateful dependency. It holds the incident store, the durable work queue, per-organization advisory locks, the run journal, the tool-result cache, incident memory and the effect ledger, so reservations, decisions and sent-markers commit atomically with the state they protect.

![NightWatch architecture](img/architecture.svg)

## The six planes

| Plane | Responsibility | Code |
|---|---|---|
| 1. Intake and admission | Turn any alert payload into a case without losing it; decide when a case may start | `nightwatch/intake`, `admission`, `correlation` |
| 2. Investigation | Plan, investigate in parallel, synthesize, verify | `nightwatch/triage`, `agents`, `dispatch`, `synthesis`, `verify`, `analyzers` |
| 3. Effects and surfaces | Make outward writes exactly-once; present results | `nightwatch/effects`, `console_api`, `slack_app`, `mcp_server`, `web` |
| 4. Transactional core | State, queue, locks, journal, ledger | `nightwatch/db.py`, `schema.sql`, `journal.py` |
| 5. Liveness | Prove workers are alive, stop stalls, reclaim dead runs | `nightwatch/liveness` |
| 6. Observability | One trace per investigation, Prometheus metrics | `nightwatch/telemetry.py`, `metrics.py` |

The tool gateway (`nightwatch/gateway`, `nightwatch/safety`) sits between the agents and every data source. The model router (`nightwatch/llm`) assigns each job to the right model tier.

## Intake and admission

- **Normalization never raises.** Alertmanager, Grafana, PagerDuty, Datadog and plain-JSON payloads map onto one shape. An unparseable payload still becomes an alert with a placeholder, because intake must not lose an alert because its payload is odd.
- **Batches and resolutions.** One webhook can carry many alerts, and a notification can be a resolution. `explode` handles both.
- **Commit before admission.** The alert row commits together with its incident before admission runs, so a crash between the two cannot lose it. An orphan-rescue loop picks up any incident left in the `new` state.
- **Dedupe, suppression, correlation.** Fingerprints drop duplicates, silences and maintenance windows suppress known noise, and correlation scores every open incident in the organization by service topology, time proximity and similarity.
- **Admission budgets.** Three budgets (concurrent runs, starts per five minutes, starts per hour) are enforced under a per-organization advisory lock, measured on the database clock so several hosts agree. Incidents that cannot start go to a durable queue with the reason stamped on every waiting row, and a drain loop starts them in severity order as budget frees up.

## Investigation

1. **Triage** asks the model for a typed plan, then pure-function filters bound it and record exactly what each dropped. Any triage failure degrades to a single `generalist` investigator, which is always safe to run.
2. **Parallel investigators** (see [AGENTS.md](AGENTS.md)) run read-only and time-boxed, and each ends by submitting a validated findings document.
3. **Synthesis** reads the stored findings from the database, never from live agent memory, and may request at most one more wave.
4. **Deterministic analyzers** run plain code over the records the investigators saw and emit typed signals that the report cross-checks.
5. **Verification** runs a timeline verifier and an isolated skeptic against the leading hypothesis. Its verdict can only lower confidence.
6. **The report** has six sections, built mostly by code. Confidence is computed from stored finding strengths, corroboration and analyzer agreement.

Every stage is wrapped so the caller always receives a report. An error in any stage produces a partial report from stored findings, with `unfinished_reason` recorded.

## Modes: measure before you trust

Correlation, recurrence, analyzers and verification each have `off`, `shadow` and `live` modes (see [CONFIGURATION.md](CONFIGURATION.md)). In `shadow` the component decides and logs but changes nothing, so a team can compare its decisions against reality before letting it act. The defaults ship conservative, and the fault laboratory measures each component in shadow before it is promoted.

## Data model

Fifteen tables. The ones that matter most:

| Table | Purpose |
|---|---|
| `incidents`, `alerts` | Cases and the alerts folded into them |
| `runs`, `run_events` | One investigation, and its append-only journal (a trigger rejects UPDATE and DELETE) |
| `findings`, `blobs` | Per-investigator findings and their bodies |
| `tool_calls`, `tool_cache` | Every tool call, and the run-scoped result cache |
| `effects` | The effect ledger: permission, dispatch and outcome axes |
| `incident_memory`, `incident_feedback` | Distilled past root causes and the human feedback that moves their trust |
| `policy_rules`, `silences`, `maintenance_windows` | Organization policy and intake suppression |

## Surfaces

- **Web console:** a dependency-free single page (no external resources, no HTML injection sinks, contrast-checked) with Incidents, Queue, Actions and a guided Tour.
- **Slack:** signed events and interactive incident controls.
- **MCP server:** read-only access to investigations and runbooks, so other assistants can query them.
- **CLI:** serve, replay, flood, lab, chaos, soak, models.

## Design decisions

The ledger of choices and reasons is in [DECISIONS.md](DECISIONS.md).

# Configuration

Every setting is read from the process environment (a local `.env` is only a convenience, and real environment variables always win). Values are validated and clamped: a malformed value falls back to its default with a warning, and there is deliberately no way to express "no limit". The full annotated list is in [`.env.example`](../.env.example).

## The essentials

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string. Unset in development, a private dev cluster is created |
| `NIGHTWATCH_API_KEY` | Required whenever a real model or live effects are configured. Sent as Bearer or `X-API-Key` |
| `LLM_PROVIDER` | `fake` (scripted demo model, always labeled) · `anthropic` · `openai` (any OpenAI-compatible endpoint) |
| `MODELS_CONFIG` | Path to the model fleet (`models.yaml`) for the tier-aware router |
| `WEBHOOK_TOKEN` | A separate token that admits only `POST /alerts/{source}` |

## Data sources (read-only)

Set the ones you have: `PROMETHEUS_URL`, `LOKI_URL`, `KUBE_API_URL`, `GITHUB_TOKEN` and `GITHUB_REPOS`, `AWS_REGION`, `DATADOG_API_KEY`, `PAGERDUTY_TOKEN`, and `RUNBOOKS_DIR`.

## Outward effects

`SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET` and `SLACK_CHANNEL` enable real Slack posts and verify `/slack/*` requests. Without a token, an in-memory fake is used. Outward posts wait for a human authorization unless `EFFECTS_AUTO_AUTHORIZE=1`.

## Component modes

Correlation, recurrence, analyzers and verification each take `off`, `shadow` or `live`:

| Variable | Default | Meaning |
|---|---|---|
| `CORR_MODE` | `shadow` | `shadow` scores merges and logs the decision without merging; `live` merges |
| `RECURRENCE_MODE` | `shadow` | Whether the recurrence verdict is applied |
| `ANALYZER_MODE` | `live` | Code-detected signals cap confidence when the leading hypothesis ignores them |
| `VERIFY_MODE` | `shadow` | The skeptic and timeline run and are shown; `live` lets them lower confidence |

Shadow mode is how a team measures a component against reality before letting it act. The guided demo runs correlation live.

## Limits

Budgets (`MAX_CONCURRENT`, `MAX_PER_WINDOW`, `WINDOW_SECONDS`, `MAX_PER_HOUR`), investigator bounds (`MAX_SUBAGENTS_PER_WAVE`, `ROLE_MAX_SECONDS`, `ROLE_MAX_TURNS`, `RUN_TIMEOUT_S`), liveness (`HEARTBEAT_S`, `STALL_IDLE_S`, `SWEEP_DEAD_AFTER_S`) and correlation weights are all environment variables with safe defaults. See `.env.example`.

## Telemetry

Set `OTEL_EXPORTER_OTLP_ENDPOINT` to export one trace per investigation (run, triage, wave, sub-agent, tool and model calls) over OTLP/HTTP to Tempo, Jaeger, Honeycomb or Grafana Cloud. Tracing is a no-op unless configured. `/metrics` serves Prometheus text format.

## Models

`models.yaml` declares each model's provider, tier (`light`, `standard`, `heavy`), cost and request pacing. A startup probe checks forced tool calling and caps any model that fails it. Run `nightwatch models check` to see what each model is trusted with.

# Third-party credits

NightWatch prefers proven public libraries over bespoke code wherever one fits. Licenses are as published by each project.

## Runtime

| Library | Used for | License |
|---|---|---|
| FastAPI, Starlette, Uvicorn | HTTP service | MIT, MIT, BSD-3-Clause |
| asyncpg, psycopg | Postgres access (event loop and heartbeat thread) | Apache-2.0, LGPL-3.0 |
| Pydantic | Typed payloads and validation | MIT |
| httpx | HTTP clients and the in-process wire emulator | BSD-3-Clause |
| anthropic, openai | Model clients | MIT, Apache-2.0 |
| Model Context Protocol Python SDK | Read-only MCP server | MIT |
| bashlex | Shell parsing for the safety grammar | GPL-3.0-or-later |
| regex, tenacity, rank-bm25, PyYAML | Pattern matching, retries, runbook search, configuration | Apache-2.0, Apache-2.0, Apache-2.0, MIT |
| boto3 | AWS read-only adapter | Apache-2.0 |
| OpenTelemetry API, SDK, OTLP exporter | Tracing | Apache-2.0 |
| Typer, Rich | Command line | MIT |

## Data and rules

| Source | Used for | License |
|---|---|---|
| Gitleaks default ruleset | Basis of `safety/secret_rules.yaml` | MIT |

## Development and quality

| Library | Used for | License |
|---|---|---|
| pytest, pytest-asyncio, pytest-rerunfailures | Test runner and async support | MIT, Apache-2.0, MPL-2.0 |
| Hypothesis | Property-based tests | MPL-2.0 |
| import-linter | Layer contracts | BSD-2-Clause |

## Services

Slack Web API, the Model Context Protocol, and model providers (Anthropic, Google Gemini, Groq, OpenRouter) are used through their public APIs under their terms of service.

## Original work

The architecture, agents, effect ledger, safety pipeline, liveness system, fault laboratory, console, fixtures and documentation in this repository are original work written for this project.

NightWatch itself is released under the [MIT License](../LICENSE). Each dependency stays under its own license; they are installed from their public packages and are not copied into this repository.

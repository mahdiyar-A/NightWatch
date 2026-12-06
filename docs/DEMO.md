# Demo guide

## Evaluate it in three minutes

Open the [live demo](https://nightwatch-p3tv.onrender.com) and choose the **Tour** tab. No sign-up and no keys. It runs on a free server that sleeps when idle, so the first visit can take about a minute. The demo runs a scripted model that is labeled as such in the interface; everything else (intake, queue, tools, gateway, ledger, report) is the real pipeline.

| Step | Do this | What it shows |
|---|---|---|
| 1 | Press **Replay it** on any incident | The full pipeline end to end: parallel rounds, report, confidence, ruled-out list, evidence |
| 2 | Open the incident and read the report | Every claim links to a record; struck-through entries are eliminated hypotheses |
| 3 | **Lose a Slack response** | The reply is thrown away mid-flight; the ledger looks before it retries; the channel count stays at 1 |
| 4 | **Send a 40-alert flood**, then open **Queue** | Dedupe, correlation and admission budgets, with the reason each case waits |
| 5 | **Proof** | Lab, crash-recovery and load-test results rendered from the committed result files |
| 6 | Open **Actions** | The effect ledger with permission, dispatch and outcome visible per action, and the approval gate |

## The five-minute script

1. **The problem (0:00).** An alert fires at 3 a.m. Show the Incidents page: each case has its cause, confidence and the actions taken.
2. **The team (0:40).** Open an incident. Point at the rounds: signal, change and state analysts each follow their own leads in parallel.
3. **The why (1:10).** Read the report: cause, computed confidence, and the ruled-out list struck through. Open one piece of evidence.
4. **The record (1:50).** Open the journal and the key: every tool call and stop is on the record, and the journal cannot be edited.
5. **Exactly once (2:20).** Run the lost-Slack-response step. Show *lookup before acting: found* and *messages in the channel: 1*.
6. **The flood (3:00).** Send the 40-alert flood and show the queue and its budgets.
7. **Proof (3:40).** Show the lab, crash recovery and load-test panels.
8. **A live incident (4:15).** Webhook in, investigators fan out, report out, Slack message held for approval.

## Run it locally

```bash
docker compose up --build   # then open http://localhost:8080 and use the Tour
```

For a real-model run, copy `.env.example` to `.env`, set `NIGHTWATCH_API_KEY` and a provider key, and see [CONFIGURATION.md](CONFIGURATION.md). In real mode the console asks for the API key and keeps it in the browser tab only.

## Send your own alert

```bash
curl -X POST http://localhost:8080/alerts/generic \
  -H "Content-Type: application/json" \
  -d '{"title":"checkout-api 5xx rate above 5%","service":"checkout-api","severity":"high"}'
```

Alertmanager, Grafana, PagerDuty and Datadog payloads are understood as they are, including batches and resolution notices.

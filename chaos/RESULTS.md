# Chaos run: worker killed mid-delivery

Each row is one real process kill (the worker is terminated while a Slack post is in flight), followed by recovery on a fresh executor. A trial passes only if exactly one message exists and the ledger says `succeeded`.

| Phase | Messages in channel | Final outcome | Attempts | Lookups | Recovery (s) | Result |
|---|---|---|---|---|---|---|
| killed_after_server_commit | 1 | succeeded | 1 | 1 | 0.0 | pass |
| killed_before_server_commit | 1 | succeeded | 2 | 2 | 0.6 | pass |
| killed_after_server_commit | 1 | succeeded | 1 | 1 | 0.0 | pass |
| killed_before_server_commit | 1 | succeeded | 2 | 2 | 1.6 | pass |
| killed_after_server_commit | 1 | succeeded | 1 | 1 | 0.0 | pass |
| killed_before_server_commit | 1 | succeeded | 2 | 2 | 1.1 | pass |

6/6 trials passed.

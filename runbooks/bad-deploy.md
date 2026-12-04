---
title: Roll back a bad deployment
services: [api, worker]
tags: [deploy, rollback, release]
owner: platform
last_reviewed: 2026-11-01
---
# Roll back a bad deployment
## Confirm
Compare the deployment time with the first errors and inspect rollout health. Check whether configuration or a database migration also changed.
## Mitigate
After approval, roll back to the last known healthy release. Verify readiness, error rate, and latency; coordinate separately if a database migration is incompatible with rollback.

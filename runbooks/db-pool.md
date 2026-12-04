---
title: Database connection pool exhaustion
services: [api, database]
tags: [database, pool, connections]
owner: data-platform
last_reviewed: 2026-11-01
---
# Database connection pool exhaustion
## Confirm
Compare active and waiting connections with the pool limit. Inspect slow queries, transaction age, and application connection timeouts.
## Mitigate
Identify long transactions and reduce excess application concurrency. Coordinate any connection termination or pool changes with the database owner, then verify latency and pool recovery.

---
title: Container out of memory
services: [api, worker]
tags: [oom, memory, kubernetes]
owner: platform
last_reviewed: 2026-11-01
---
# Container out of memory
## Confirm
Check container termination reason for OOMKilled and compare memory usage with the configured limit. Inspect recent traffic and deployment changes.
## Mitigate
Reduce load or scale replicas if capacity allows. After approval, adjust the memory limit or roll back a confirmed regression. Capture a heap profile before restarting where possible.

# Runbook: upstream 429 / quota exceeded
Find who is consuming the quota (shared keys hide the caller): compare requests per second per client with the vendor limit. Throttle or pause the bulk consumer, give batch work its own key or a rate limiter, and make clients honour Retry-After.

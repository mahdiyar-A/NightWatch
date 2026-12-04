# Runbook: certificate expiry
Check `notAfter` on the Certificate and its Ready condition, then the Order/Challenge for the reason renewal failed (DNS-01 credentials, HTTP-01 reachability, CA rate limits). Renewal should start 30 days before expiry: a long failing streak means alerting on renewal was missing.

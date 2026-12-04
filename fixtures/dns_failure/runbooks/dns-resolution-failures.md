# Runbook: DNS resolution failures
Separate cluster-internal names from external names. If only external names fail, inspect the CoreDNS Corefile (the `forward` plugin sends non-cluster names upstream) and recent edits to it. If everything fails, check CoreDNS pod health and endpoints.

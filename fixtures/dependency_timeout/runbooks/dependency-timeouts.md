# Runbook: timeouts calling a dependency
Follow the call chain: the service that logs `deadline exceeded` is usually a victim. Find the dependency's own latency and errors, then its upstreams. Consider circuit breakers, timeouts shorter than the chain depth, and caching quotes.

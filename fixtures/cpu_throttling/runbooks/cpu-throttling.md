# Runbook: slow service, no errors
Compare CPU usage with the CPU limit and look at the CFS throttled-periods ratio. A usage line flat at the limit with a high throttled ratio is throttling even if the node has spare CPU. Raise or remove the limit, or reduce concurrency.

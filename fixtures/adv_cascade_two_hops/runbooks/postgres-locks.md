# Runbook: database lock pile-up
Find the blocking pid in pg_stat_activity, check its state and age, and confirm with the owner before terminating it. Long idle-in-transaction sessions are the usual cause.

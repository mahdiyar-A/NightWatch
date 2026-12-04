# Runbook: Postgres failover
Promote the replica with the lowest replay lag, repoint the writer endpoint, verify replication slots. Expect 20-40s of connection errors.

# Runbook: rotating API keys
Create the new key, deploy it to the secret store, restart consumers one at a time, revoke the old key after 24h. Never paste keys into tickets.

# Runbook: regression after a deploy
Correlate the error step with `deploy_history`. A merge is not a deploy: check `deployed`. Compare the stack trace with the diff, roll back to the previous revision (kubectl rollout undo), then fix forward.

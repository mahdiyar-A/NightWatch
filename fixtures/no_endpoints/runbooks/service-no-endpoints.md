# Runbook: Service has no endpoints
Compare `spec.selector` of the Service with the labels on the Ready pods. An empty Endpoints object with healthy pods almost always means a selector/label mismatch (often after a chart or label refactor). If pods are NotReady, debug readiness instead.

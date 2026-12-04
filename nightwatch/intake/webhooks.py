"""Understand the webhook shapes monitoring tools really send.

One POST can carry many alerts (Alertmanager and Grafana batch them), a notification can be a
resolution rather than a new problem, and each vendor hides the service name somewhere different.
`explode` turns any of those into plain alert dicts (title, service, severity, source_alert_id,
payload) that `normalize` already understands. It never raises: anything unrecognised is passed
through untouched so the generic path handles it.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

_PRIORITY = {"P1": "critical", "P2": "high", "P3": "medium", "P4": "low", "P5": "info"}
_SERVICE_LABELS = ("service", "app", "application", "job", "deployment", "component", "namespace", "instance", "pod")


def _stable_id(*parts: Any) -> str:
    return "wh-" + hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _from_labels(alert: dict[str, Any]) -> dict[str, Any] | None:
    """Alertmanager / Grafana unified alerting."""
    if str(alert.get("status", "firing")).lower() == "resolved":
        return None
    labels = alert.get("labels") or {}
    ann = alert.get("annotations") or {}
    name = labels.get("alertname") or ""
    summary = ann.get("summary") or ann.get("description") or ""
    title = f"{name}: {summary}" if name and summary and name not in summary else (summary or name or "alert")
    service = next((str(labels[k]) for k in _SERVICE_LABELS if labels.get(k)), None)
    return {"title": title, "service": service, "severity": labels.get("severity"),
            # The label-set fingerprint repeats across separate outages; the occurrence start time tells them apart,
            # while repeat notifications of the same firing keep one id and still dedupe.
            "source_alert_id": f"{alert['fingerprint']}:{alert.get('startsAt', '')}" if alert.get("fingerprint")
            else _stable_id(labels, alert.get("startsAt")),
            "payload": {**alert, **({"scenario": labels["scenario"]} if labels.get("scenario") else {})}}


def _pagerduty(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    ev = raw.get("event")
    if isinstance(ev, dict) and isinstance(ev.get("data"), dict):          # webhooks v3
        if ev.get("event_type") not in (None, "incident.triggered", "incident.reopened"):
            return []
        d = ev["data"]
        pri = (d.get("priority") or {}).get("summary")
        return [{"title": d.get("title") or "PagerDuty incident", "service": (d.get("service") or {}).get("summary"),
                 "severity": _PRIORITY.get(pri) or ("critical" if d.get("urgency") == "high" else "medium"),
                 "source_alert_id": d.get("id") or ev.get("id"), "payload": raw}]
    msgs = raw.get("messages")
    if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict) and "incident" in msgs[0]:   # webhooks v2
        out = []
        for m in msgs:
            if m.get("event") not in ("incident.trigger", "incident.unacknowledge"):
                continue
            i = m.get("incident") or {}
            out.append({"title": i.get("title") or (i.get("trigger_summary_data") or {}).get("subject") or "PagerDuty incident",
                        "service": (i.get("service") or {}).get("name"),
                        "severity": "critical" if i.get("urgency") == "high" else "medium",
                        "source_alert_id": i.get("id"), "payload": m})
        return out
    return None


def _datadog(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    if "alert_priority" not in raw and "event_type" not in raw and "last_updated" not in raw:
        return None
    tags = raw.get("tags") or ""
    tag_list = tags.split(",") if isinstance(tags, str) else [str(t) for t in tags]
    kv = dict(t.split(":", 1) for t in (x.strip() for x in tag_list) if ":" in t)
    if str(raw.get("alert_transition") or raw.get("transition") or "").lower() in ("recovered", "resolved"):
        return []
    return [{"title": raw.get("title") or raw.get("event_title") or "Datadog monitor",
             "service": kv.get("service") or kv.get("kube_deployment") or kv.get("host"),
             "severity": _PRIORITY.get(str(raw.get("alert_priority", "")).upper()),
             "source_alert_id": raw.get("id") or raw.get("event_id"), "payload": raw}]


def _cloudwatch_sns(raw: dict[str, Any]) -> list[dict[str, Any]] | None:
    if raw.get("Type") != "Notification" or "Message" not in raw:
        return None
    try:
        msg = json.loads(raw["Message"]) if isinstance(raw["Message"], str) else raw["Message"]
    except ValueError:
        return None
    if not isinstance(msg, dict) or "AlarmName" not in msg:
        return None
    if msg.get("NewStateValue") != "ALARM":
        return []
    dims = (msg.get("Trigger") or {}).get("Dimensions") or []
    service = next((str(d.get("value")) for d in dims if isinstance(d, dict) and d.get("value")), None)
    return [{"title": f"{msg['AlarmName']}: {msg.get('NewStateReason', '')}".strip(": "), "service": service,
             "severity": "high", "source_alert_id": raw.get("MessageId") or _stable_id(msg.get("AlarmArn"), msg.get("StateChangeTime")),
             "payload": msg}]


def explode(source: str, raw: Any) -> list[dict[str, Any]]:
    """Return the alerts carried by one webhook body. An empty list means "nothing to investigate" (e.g. a resolution)."""
    try:
        if not isinstance(raw, dict):
            return [raw]
        alerts = raw.get("alerts")
        if isinstance(alerts, list) and alerts and all(isinstance(a, dict) and "labels" in a for a in alerts):
            return [a for a in (_from_labels(x) for x in alerts) if a]
        for fn in (_pagerduty, _cloudwatch_sns, _datadog):
            found = fn(raw)
            if found is not None:
                return found
    except Exception:  # noqa: BLE001 - unrecognised shapes fall through to the generic normalizer
        pass
    return [raw]

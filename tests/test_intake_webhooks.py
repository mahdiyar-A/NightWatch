"""Real-shaped payloads from common monitoring tools."""
import json

from nightwatch.intake.normalize import normalize
from nightwatch.intake.webhooks import explode

AM = {"status": "firing", "alerts": [
    {"status": "firing", "labels": {"alertname": "HighErrorRate", "service": "checkout", "severity": "critical"},
     "annotations": {"summary": "5xx above 30%"}, "startsAt": "2026-12-04T10:00:00Z", "fingerprint": "abc"},
    {"status": "firing", "labels": {"alertname": "HighLatency", "job": "checkout-api", "severity": "warning"},
     "annotations": {"summary": "p99 high"}, "fingerprint": "def"},
    {"status": "resolved", "labels": {"alertname": "Old", "service": "x"}, "fingerprint": "old"}]}


def norm_all(source, raw):
    return [normalize(source, a) for a in explode(source, raw)]


def test_alertmanager_batch_is_split_and_resolved_dropped():
    out = norm_all("alertmanager", AM)
    assert len(out) == 2
    assert out[0].service == "checkout" and out[0].severity == "critical" and out[0].source_alert_id == "abc:2026-12-04T10:00:00Z"
    assert "5xx" in out[0].title and out[1].service == "checkout-api"


def test_pagerduty_v3_and_resolution():
    trig = {"event": {"id": "E1", "event_type": "incident.triggered", "data": {
        "id": "PQR", "title": "DB connection errors", "urgency": "high", "service": {"summary": "orders-db"}}}}
    n = norm_all("pagerduty", trig)[0]
    assert (n.title, n.service, n.severity, n.source_alert_id) == ("DB connection errors", "orders-db", "critical", "PQR")
    assert explode("pagerduty", {"event": {"event_type": "incident.resolved", "data": {"id": "PQR"}}}) == []


def test_datadog_tags_and_priority():
    n = norm_all("datadog", {"id": "123", "title": "CPU high", "alert_priority": "P2", "tags": "env:prod,service:web"})[0]
    assert n.service == "web" and n.severity == "high" and n.source_alert_id == "123"


def test_cloudwatch_sns_alarm_vs_ok():
    body = {"Type": "Notification", "MessageId": "m1", "Message": json.dumps({
        "AlarmName": "HighCPU", "NewStateValue": "ALARM", "NewStateReason": "Threshold crossed",
        "Trigger": {"Dimensions": [{"name": "InstanceId", "value": "i-1"}]}})}
    n = norm_all("cloudwatch", body)[0]
    assert "HighCPU" in n.title and n.service == "i-1"
    ok = {**body, "Message": json.dumps({"AlarmName": "HighCPU", "NewStateValue": "OK"})}
    assert explode("cloudwatch", ok) == []


def test_unknown_and_malformed_shapes_pass_through_without_raising():
    assert explode("x", {"title": "t", "service": "s"}) == [{"title": "t", "service": "s"}]
    assert explode("x", {"alerts": "nope"}) == [{"alerts": "nope"}]
    assert explode("x", ["a list"]) == [["a list"]]
    assert explode("x", {"Type": "Notification", "Message": "{not json"}) == [{"Type": "Notification", "Message": "{not json"}]

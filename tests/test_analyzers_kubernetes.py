"""Workload-state analyzers on real fixture records (positives) and on the fixtures' noise records (negatives)."""
from __future__ import annotations

import json
from pathlib import Path

from nightwatch.analyzers import Records, ingest, run_analyzers
from nightwatch.analyzers.kubernetes import CrashLoop, ImagePullFailure, NoEndpoints, OOMKilled

FIX = Path(__file__).resolve().parents[1] / "fixtures"
FILES = [("logs", "logs"), ("metrics", "metrics"), ("k8s", "runtime_state"), ("deploys", "change_history")]


def records(name: str, keep=lambda r: True) -> Records:
    rec = Records()
    for f, cap in FILES:
        path = FIX / name / f"{f}.json"
        if not path.exists():
            continue
        rows = [r for r in json.loads(path.read_text(encoding="utf-8")) if keep(r)]
        ingest(rec, json.dumps({"results": rows}), cap)
    return rec


def noise(r: dict) -> bool:
    return "-n" in r["id"]          # fixture convention: log-n017, k8s-n01, metric-n02 are background noise


def test_oom_killed_strong_from_pod_status_and_log():
    [s] = OOMKilled().analyze(records("oom_killed"))
    assert s.strength == "strong" and s.evidence_ids[0] == "k8s-001" and "log-002" in s.evidence_ids
    assert s.first_seen and "OOMKilled" in s.detail


def test_oom_log_only_is_moderate():
    [s] = OOMKilled().analyze(records("oom_killed", keep=lambda r: r["id"] == "log-002"))
    assert s.strength == "moderate" and s.evidence_ids == ("log-002",)


def test_oom_in_kubernetes_api_shape():
    pod = {"id": "k8s-pod-a", "kind": "Pod", "name": "a", "status": {"containerStatuses": [
        {"name": "c", "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}, "restartCount": 7}]}}
    rec = Records(k8s=[pod])
    assert OOMKilled().analyze(rec)[0].strength == "strong"
    assert CrashLoop().analyze(rec) == []        # restarts explained by OOM are not reported as a crash loop


def test_crash_loop_strong_from_waiting_reason():
    [s] = CrashLoop().analyze(records("crash_loop_bad_config"))
    assert s.strength == "strong" and s.evidence_ids[0] == "k8s-001"


def test_restarts_alone_are_moderate():
    pod = {"id": "p", "kind": "pod", "status": {"restartCount": 5, "phase": "Running"}}
    assert CrashLoop().analyze(Records(k8s=[pod]))[0].strength == "moderate"
    calm = {"id": "q", "kind": "pod", "status": {"restartCount": 2}}
    assert CrashLoop().analyze(Records(k8s=[calm])) == []


def test_image_pull_failure():
    [s] = ImagePullFailure().analyze(records("image_pull_backoff"))
    assert s.strength == "strong" and {"k8s-001", "log-001"} <= set(s.evidence_ids)


def test_no_endpoints_from_endpoints_and_service_objects():
    [s] = NoEndpoints().analyze(records("no_endpoints"))
    assert s.strength == "strong" and {"k8s-001", "k8s-003"} <= set(s.evidence_ids) and "orders-web" in s.detail


def test_no_endpoints_api_shape_omits_subsets():
    empty = {"id": "e1", "kind": "Endpoints", "name": "svc", "status": {}, "object": {"metadata": {"name": "svc"}}}
    full = {"id": "e2", "kind": "endpoints", "name": "ok", "status": {},
            "object": {"subsets": [{"addresses": [{"ip": "10.0.0.1"}]}]}}
    unknown = {"id": "e3", "kind": "endpoints", "name": "?", "status": {}}      # no shape to judge: silent
    [s] = NoEndpoints().analyze(Records(k8s=[empty, full, unknown]))
    assert s.evidence_ids == ("e1",)


def test_noise_records_trigger_no_workload_signal():
    for d in sorted(p.parent.name for p in FIX.glob("*/truth.yaml")):
        sigs = [s for s in run_analyzers(records(d, keep=noise))
                if s.kind in {"oom_killed", "crash_loop", "image_pull_failure", "no_endpoints"}]
        assert sigs == [], (d, sigs)

"""Resource-exhaustion analyzers: disk, CPU throttling, DB connection pool."""
from __future__ import annotations

from test_analyzers_kubernetes import FIX, noise, records

from nightwatch.analyzers import Records, run_analyzers
from nightwatch.analyzers.resources import CPUThrottled, DBPoolExhausted, DiskFull, quantity


def metric(i: str, name: str, values: list[float]) -> dict:
    return {"id": i, "metric": name, "service": "svc",
            "points": [{"ts": f"2026-03-01T10:0{n}:00Z", "value": v} for n, v in enumerate(values)]}


def test_disk_full_from_volume_metric_and_pvc():
    [s] = DiskFull().analyze(records("disk_full"))
    assert s.strength == "strong" and {"metric-disk-001", "k8s-001", "log-004"} <= set(s.evidence_ids)


def test_disk_ratio_and_percent_scales():
    assert DiskFull().analyze(Records(metrics=[metric("m1", "node_filesystem_usage_ratio", [0.5, 0.97])]))
    assert DiskFull().analyze(Records(metrics=[metric("m2", "kubelet_volume_stats_used_percent", [40, 60, 80])])) == []


def test_disk_log_only_is_moderate():
    rec = Records(logs=[{"id": "l1", "ts": "2026-03-01T10:00:00Z", "message": "write x: no space left on device"}])
    assert DiskFull().analyze(rec)[0].strength == "moderate"


def test_quantity_parsing():
    assert quantity("200Gi") == 200 * 2**30 and quantity("199.6Gi") > quantity("199Gi")
    assert quantity("512M") == 512e6 and quantity("lots") is None and quantity(None) is None


def test_cpu_throttled_needs_three_samples_over_a_quarter():
    [s] = CPUThrottled().analyze(records("cpu_throttling"))
    assert s.strength == "strong" and s.evidence_ids == ("metric-thr-001",)
    blip = Records(metrics=[metric("m", "container_cpu_cfs_throttled_periods_ratio", [0.02, 0.9, 0.9, 0.03])])
    assert CPUThrottled().analyze(blip) == []


def test_db_pool_exhausted_from_pool_wait_logs():
    [s] = DBPoolExhausted().analyze(records("db_pool_exhausted"))
    assert s.strength == "moderate" and set(s.evidence_ids) == {"log-002", "log-003"}


def test_noise_records_trigger_no_resource_signal():
    for d in sorted(p.parent.name for p in FIX.glob("*/truth.yaml")):
        sigs = [s for s in run_analyzers(records(d, keep=noise))
                if s.kind in {"disk_full", "cpu_throttled", "db_pool_exhausted"}]
        assert sigs == [], (d, sigs)

"""Resource-exhaustion analyzers: full disks, CPU throttling, exhausted database connection pools."""
from __future__ import annotations

import re

from .base import (MODERATE, STRONG, Records, Signal, as_dict, k8s_kind, log_text, make_signal, point_values,
                   regex)

DISK_LOG = regex(r"no space left on device|disk quota exceeded|\bENOSPC\b")
DISK_METRIC = re.compile(r"(volume|disk|filesystem|\bfs\b|_fs_).*(used|usage|util|full)", re.IGNORECASE)
DISK_FULL = 0.95
POOL_LOG = regex(r"remaining connection slots|pool exhausted|too many clients|timeout (acquiring|waiting for) "
                 r"connection|waiting for connection from pool")
THROTTLE_RATIO, THROTTLE_POINTS = 0.25, 3
_UNITS = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12, "ki": 2**10, "mi": 2**20, "gi": 2**30, "ti": 2**40}
_QTY = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([kmgt]i?)?b?\s*$", re.IGNORECASE)


def quantity(text: object) -> float | None:
    """Parse a Kubernetes-style storage quantity ("200Gi", "199.6Gi", "512M"); None if it is not one."""
    m = _QTY.match(str(text)) if text is not None else None
    if not m:
        return None
    return float(m.group(1)) * _UNITS[(m.group(2) or "").lower()]


def _disk_metric_full(r: dict) -> bool:
    if not DISK_METRIC.search(str(r.get("metric", ""))):
        return False
    vals = point_values(r)
    if not vals:
        return False
    peak = max(vals)
    return peak >= (DISK_FULL * 100 if peak > 1 or "percent" in str(r.get("metric", "")).lower() else DISK_FULL)


def _pvc_full(r: dict) -> bool:
    if k8s_kind(r) not in ("pvc", "persistentvolumeclaim", "volume"):
        return False
    st = as_dict(r.get("status"))
    cap, used = quantity(st.get("capacity")), quantity(st.get("used"))
    return bool(cap and used is not None and used / cap >= DISK_FULL)


class DiskFull:
    name = "disk_full"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.metrics if _disk_metric_full(r)]
        hits += [(r, STRONG) for r in rec.k8s if _pvc_full(r)]
        hits += [(r, MODERATE) for r in rec.logs if DISK_LOG.search(log_text(r))]
        detail = (f"volume usage at or above {int(DISK_FULL * 100)}%" if any(s == STRONG for _, s in hits)
                  else f"{len(hits)} log line(s) report no space left on device")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


class CPUThrottled:
    name = "cpu_throttled"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = []
        for r in rec.metrics:
            if "throttl" in str(r.get("metric", "")).lower():
                vals = point_values(r)
                if max(vals, default=0) <= 1 and sum(v > THROTTLE_RATIO for v in vals) >= THROTTLE_POINTS:
                    hits.append((r, STRONG))
        sig = make_signal(self.name, hits, f"CPU throttled in more than {int(THROTTLE_RATIO * 100)}% of periods "
                                           f"for at least {THROTTLE_POINTS} samples")
        return [sig] if sig else []


class DBPoolExhausted:
    name = "db_pool_exhausted"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, MODERATE) for r in rec.logs if POOL_LOG.search(log_text(r))]
        sig = make_signal(self.name, hits, f"{len(hits)} log line(s) report waiting on an exhausted connection pool")
        return [sig] if sig else []


ANALYZERS = [DiskFull(), CPUThrottled(), DBPoolExhausted()]

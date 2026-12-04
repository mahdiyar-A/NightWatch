"""Workload-state analyzers: OOM kills, crash loops, image pulls, services with no endpoints."""
from __future__ import annotations

from .base import (MODERATE, STRONG, Records, Signal, as_dict, as_list, container_states, k8s_kind, log_text,
                   make_signal, num, point_values, reasons, regex)

OOM_LOG = regex(r"OOMKilled|out of memory|oom[-_ ]?kill|Killed process \d+")
CRASH_LOG = regex(r"CrashLoopBackOff|Back-off restarting failed container")
PULL_LOG = regex(r"ErrImagePull|ImagePullBackOff|Failed to pull image|manifest unknown")
ENDPOINTS_LOG = regex(r"no endpoints available|no healthy upstream")
PULL_REASONS = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName"}
RESTART_THRESHOLD = 3


def _oom_terminated(rec: dict) -> bool:
    return any("OOMKilled" in (reasons(cs, "lastState", "terminated"), reasons(cs, "state", "terminated"))
               for cs in container_states(rec))


class OOMKilled:
    name = "oom_killed"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.k8s if _oom_terminated(r)]
        hits += [(r, MODERATE) for r in rec.logs if OOM_LOG.search(log_text(r))]
        detail = (f"{sum(1 for _, s in hits if s == STRONG)} container(s) last terminated with reason OOMKilled"
                  if any(s == STRONG for _, s in hits) else f"{len(hits)} log line(s) report out-of-memory kills")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


class CrashLoop:
    name = "crash_loop"

    def analyze(self, rec: Records) -> list[Signal]:
        hits: list[tuple[dict, str]] = []
        for r in rec.k8s:
            states = container_states(r)
            if any(reasons(cs, "state", "waiting") == "CrashLoopBackOff" for cs in states):
                hits.append((r, STRONG))
            elif not _oom_terminated(r) and max((num(cs.get("restartCount")) or 0 for cs in states), default=0) >= RESTART_THRESHOLD:
                hits.append((r, MODERATE))      # restarts alone: could be a crash loop, could be anything else
        for r in rec.metrics:
            vals = point_values(r)
            if "restart" in str(r.get("metric", "")).lower() and len(vals) >= 2 and vals[-1] - vals[0] >= RESTART_THRESHOLD:
                hits.append((r, MODERATE))
        hits += [(r, MODERATE) for r in rec.logs if CRASH_LOG.search(log_text(r))]
        strong = sum(1 for _, s in hits if s == STRONG)
        detail = (f"{strong} container(s) waiting in CrashLoopBackOff" if strong
                  else f"repeated restarts seen in {len(hits)} record(s)")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


class ImagePullFailure:
    name = "image_pull_failure"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.k8s
                if any(reasons(cs, "state", "waiting") in PULL_REASONS for cs in container_states(r))]
        hits += [(r, MODERATE) for r in rec.logs if PULL_LOG.search(log_text(r))]
        strong = sum(1 for _, s in hits if s == STRONG)
        detail = (f"{strong} container(s) waiting on an image pull error" if strong
                  else f"{len(hits)} log line(s) report image pull failures")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


def _no_endpoints(r: dict) -> bool:
    kind, status, obj = k8s_kind(r), as_dict(r.get("status")), as_dict(r.get("object"))
    if kind == "endpoints":
        if "subsets" in status:
            subsets = status.get("subsets")
        elif obj:
            subsets = obj.get("subsets")           # the API omits `subsets` entirely when there are none
        else:
            return False                           # shape unknown: say nothing rather than guess
        return not any(as_list(as_dict(s).get("addresses")) for s in as_list(subsets))
    if kind == "service" and "endpoints" in status:
        return not as_list(status.get("endpoints"))
    if kind == "endpointslice" and obj and "endpoints" in obj:
        return not as_list(obj.get("endpoints"))
    return False


class NoEndpoints:
    name = "no_endpoints"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.k8s if _no_endpoints(r)]
        hits += [(r, MODERATE) for r in rec.logs if ENDPOINTS_LOG.search(log_text(r))]
        names = sorted({str(r.get("name")) for r, s in hits if s == STRONG and r.get("name")})
        detail = (f"service endpoints are empty: {', '.join(names)}" if names
                  else f"{len(hits)} log line(s) report no available endpoints")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


ANALYZERS = [OOMKilled(), CrashLoop(), ImagePullFailure(), NoEndpoints()]

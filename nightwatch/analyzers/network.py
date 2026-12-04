"""Network-path analyzers: expired certificates, DNS failures, dependency timeouts, upstream rate limits."""
from __future__ import annotations

from .base import (MODERATE, STRONG, Records, Signal, as_dict, as_list, k8s_kind, log_text, make_signal,
                   point_values, regex)

CERT_LOG = regex(r"x509: certificate has expired|certificate has expired|certificate verify failed.*expired"
                 r"|expired certificate")
# NXDOMAIN is deliberately absent: search-domain expansion produces it all day in a healthy cluster.
DNS_LOG = regex(r"no such host|lookup \S+ on \S+:53|server misbehaving|SERVFAIL|\bREFUSED\b")
TIMEOUT_LOG = regex(r"context deadline exceeded|read timeout|i/o timeout|timed out|Gateway Timeout"
                    r"|upstream\b.*\btimeout")
RATE_LOG = regex(r"\b429\b|Too Many Requests|rate limit exceeded|quota exceeded")
RATE_LOG_MIN = 5            # a couple of 429s is normal client behaviour; five in the window is a pattern
RATE_RATIO, RATE_POINTS = 0.10, 2


def _cert_expired_object(r: dict) -> bool:
    if k8s_kind(r) != "certificate":
        return False
    for c in as_list(as_dict(r.get("status")).get("conditions")):
        c = as_dict(c)
        if str(c.get("reason", "")).lower() == "expired":
            return True
        if c.get("type") == "Ready" and str(c.get("status")) == "False" and "expired" in str(c.get("message", "")).lower():
            return True
    return False


class CertExpired:
    name = "cert_expired"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.k8s if _cert_expired_object(r)]
        hits += [(r, MODERATE) for r in rec.logs if CERT_LOG.search(log_text(r))]
        names = sorted({str(r.get("name")) for r, s in hits if s == STRONG and r.get("name")})
        detail = (f"certificate object(s) report Expired: {', '.join(names)}" if names
                  else f"{len(hits)} log line(s) report an expired certificate")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


def _dns_error_metric(r: dict) -> bool:
    name = str(r.get("metric", "")).lower()
    if "dns" not in name or not any(k in name for k in ("refused", "servfail", "error", "fail")):
        return False
    vals = point_values(r)
    return bool(vals) and max(vals) >= 10 and max(vals) >= 10 * max(vals[0], 1)


class DNSFailure:
    name = "dns_failure"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.metrics if _dns_error_metric(r)]
        hits += [(r, MODERATE) for r in rec.logs if DNS_LOG.search(log_text(r))]
        detail = ("DNS error responses rose sharply" if any(s == STRONG for _, s in hits)
                  else f"{len(hits)} log line(s) report name resolution failures")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


class DependencyTimeout:
    name = "dependency_timeout"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, MODERATE) for r in rec.logs if TIMEOUT_LOG.search(log_text(r))]
        sig = make_signal(self.name, hits, f"{len(hits)} log line(s) report calls timing out")
        return [sig] if sig else []


def _rate_metric(r: dict) -> bool:
    name = str(r.get("metric", "")).lower()
    if not any(k in name for k in ("429", "rate_limit", "ratelimit")):
        return False
    vals = point_values(r)
    # ratios are 0..1; anything bigger is a count, where "sustained non-zero" is the signal
    breach = [v for v in vals if (v >= RATE_RATIO if max(vals, default=0) <= 1 else v > 0)]
    return len(breach) >= RATE_POINTS


class RateLimited:
    name = "rate_limited"

    def analyze(self, rec: Records) -> list[Signal]:
        hits = [(r, STRONG) for r in rec.metrics if _rate_metric(r)]
        logs = [r for r in rec.logs if RATE_LOG.search(log_text(r))]
        if len(logs) >= RATE_LOG_MIN or hits:
            hits += [(r, MODERATE) for r in logs]
        detail = ("upstream 429 / rate-limit responses are sustained" if any(s == STRONG for _, s in hits)
                  else f"{len(logs)} log line(s) report rate limiting")
        sig = make_signal(self.name, hits, detail)
        return [sig] if sig else []


ANALYZERS = [CertExpired(), DNSFailure(), DependencyTimeout(), RateLimited()]

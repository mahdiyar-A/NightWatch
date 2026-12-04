"""Network-path analyzers: expired certificates, DNS, dependency timeouts, upstream rate limits."""
from __future__ import annotations

from test_analyzers_kubernetes import FIX, noise, records

from nightwatch.analyzers import Records, run_analyzers
from nightwatch.analyzers.network import CertExpired, DependencyTimeout, DNSFailure, RateLimited


def log(i: str, msg: str, level: str = "error", ts: str = "2026-03-01T10:00:00Z") -> dict:
    return {"id": i, "ts": ts, "service": "svc", "level": level, "message": msg}


def test_cert_expired_strong_from_certificate_object():
    [s] = CertExpired().analyze(records("expired_certificate"))
    assert s.strength == "strong" and s.evidence_ids[0] == "k8s-001" and "log-001" in s.evidence_ids
    assert "payments-gw-tls" in s.detail


def test_cert_expired_log_only_is_moderate():
    [s] = CertExpired().analyze(Records(logs=[log("l1", "TLS handshake error: x509: certificate has expired")]))
    assert s.strength == "moderate"


def test_dns_failure_metric_is_strong_and_logs_cited():
    [s] = DNSFailure().analyze(records("dns_failure"))
    assert s.strength == "strong" and {"metric-dns-001", "log-001", "log-002"} <= set(s.evidence_ids)
    assert "log-005" not in s.evidence_ids and "log-006" not in s.evidence_ids     # expected NXDOMAIN noise


def test_nxdomain_alone_is_not_a_dns_failure():
    rec = Records(logs=[log("l1", '"A IN api.example.prod.svc.cluster.local." NXDOMAIN (search-domain expansion)', "info")])
    assert DNSFailure().analyze(rec) == []


def test_dependency_timeout_is_moderate_and_ignores_soft_deadlines():
    [s] = DependencyTimeout().analyze(records("dependency_timeout"))
    assert s.strength == "moderate" and {"log-001", "log-002"} <= set(s.evidence_ids)
    soft = Records(logs=[log("l1", "request rid=ab12 exceeded soft deadline (800ms) but completed", "warn")])
    assert DependencyTimeout().analyze(soft) == []


def test_rate_limited_from_sustained_429_ratio():
    [s] = RateLimited().analyze(records("rate_limited_upstream"))
    assert s.strength == "strong" and s.evidence_ids[0] == "metric-429-001"


def test_a_few_429_log_lines_are_not_a_pattern_but_five_are():
    few = Records(logs=[log(f"l{i}", "upstream returned 429 Too Many Requests") for i in range(4)])
    assert RateLimited().analyze(few) == []
    many = Records(logs=[log(f"l{i}", "upstream returned 429 Too Many Requests") for i in range(5)])
    assert RateLimited().analyze(many)[0].strength == "moderate"


def test_noise_records_trigger_no_network_signal():
    for d in sorted(p.parent.name for p in FIX.glob("*/truth.yaml")):
        sigs = [s for s in run_analyzers(records(d, keep=noise))
                if s.kind in {"cert_expired", "dns_failure", "dependency_timeout", "rate_limited"}]
        assert sigs == [], (d, sigs)

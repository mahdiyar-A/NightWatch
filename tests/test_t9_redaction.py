"""T9: seeded secrets never reach model input, DB rows or logs; redaction is idempotent.

Secrets are synthesised at test time (never committed as literals)."""
from __future__ import annotations

import base64
import json
import logging
import random
import string

import pytest
from hypothesis import given, settings as hsettings, strategies as st

from nightwatch import metrics
from nightwatch.config import Settings
from nightwatch.gateway import Gateway
from nightwatch.llm import FakeLLM, text_response
from nightwatch.providers.base import CallContext, ProviderRegistry, ToolResult, ToolSpec
from nightwatch.safety import redaction
from nightwatch.safety.redaction import OVERLAP_CHARS, redact, redact_obj

RND = random.Random(1234)


def _rand(alphabet: str, n: int) -> str:
    return "".join(RND.choice(alphabet) for _ in range(n))


def _b64url(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


AWS_KEY = "AKIA" + _rand(string.ascii_uppercase + "234567", 16)
AWS_SECRET = _rand(string.ascii_letters + string.digits + "/+", 40)
JWT = (_b64url({"alg": "HS256", "typ": "JWT"}) + "." + _b64url({"sub": "svc-checkout", "iat": 1764547200})
       + "." + _rand(string.ascii_letters + string.digits + "_-", 43))
PEM_BODY = "\n".join(_rand(string.ascii_letters + string.digits + "+/", 64) for _ in range(25))
PEM = f"-----BEGIN RSA PRIVATE KEY-----\n{PEM_BODY}\n-----END RSA PRIVATE KEY-----"
DB_PASSWORD_B64 = base64.b64encode(_rand(string.ascii_letters + string.digits, 24).encode()).decode()
API_TOKEN_B64 = base64.b64encode(("tok_" + _rand(string.ascii_letters, 30)).encode()).decode()
K8S_SECRET_YAML = f"""apiVersion: v1
data:
  password: {DB_PASSWORD_B64}
  token: {API_TOKEN_B64}
kind: Secret
metadata:
  annotations:
    kubectl.kubernetes.io/last-applied-configuration: |
      {{"apiVersion":"v1","data":{{"password":"{DB_PASSWORD_B64}","token":"{API_TOKEN_B64}"}},"kind":"Secret","metadata":{{"name":"db-creds"}}}}
  name: db-creds
  namespace: prod
type: Opaque
"""
SECRETS = {"aws_key": AWS_KEY, "aws_secret": AWS_SECRET, "jwt": JWT, "pem": PEM_BODY.split("\n")[3],
           "k8s_password": DB_PASSWORD_B64, "k8s_token": API_TOKEN_B64}


def _assert_clean(text: str, where: str) -> None:
    for name, s in SECRETS.items():
        assert s not in text, f"{name} leaked into {where}"


def test_each_seeded_secret_is_redacted():
    cases = {
        f"aws_access_key_id={AWS_KEY}": "aws-access-token",
        f"aws_secret_access_key = {AWS_SECRET}": "aws-secret-access-key",
        f"Authorization: Bearer {JWT}": None,
        f"got token {JWT} from idp": "jwt",
        f"key file:\n{PEM}\nend": "private-key",
    }
    for text, rule in cases.items():
        out = redact(text)
        _assert_clean(out, text[:20])
        if rule:
            assert f"[REDACTED:{rule}]" in out, out


def test_kubectl_get_secret_yaml_and_json():
    out = redact(K8S_SECRET_YAML)
    _assert_clean(out, "k8s yaml")
    assert "name: db-creds" in out and "namespace: prod" in out      # non-secret fields survive
    as_json = json.dumps({"apiVersion": "v1", "kind": "Secret",
                          "data": {"password": DB_PASSWORD_B64, "token": API_TOKEN_B64},
                          "metadata": {"name": "db-creds"}}, indent=2)
    out = redact(as_json)
    _assert_clean(out, "k8s json")
    assert '"name": "db-creds"' in out


def test_configmap_data_is_not_redacted():
    cm = "apiVersion: v1\ndata:\n  LOG_LEVEL: debug\n  POOL_SIZE: '20'\nkind: ConfigMap\n"
    assert redact(cm) == cm


def test_ordinary_text_untouched():
    text = "2026-12-01 ERROR OOMKilled container=api restarts=7 token: required password: changeme"
    assert redact(text) == text


def test_secret_straddling_the_scan_cut():
    cap = 10_000
    for offset in (5, 20, 60):          # cut falls inside the secret at several points
        text = "x" * (cap - offset) + " " + JWT + " " + "y" * (OVERLAP_CHARS * 2)
        out = redact(text, max_chars=cap)
        assert JWT not in out and JWT[:offset - 1] not in out[cap - offset - 5:]
        assert "[REDACTED:jwt]" in out and "chars dropped" in out
        assert len(out) < cap + 200
    pem_text = "z" * (cap - 100) + "\n" + PEM + "\n" + "w" * (OVERLAP_CHARS * 2)
    out = redact(pem_text, max_chars=cap)
    _assert_clean(out, "pem straddle")


def test_idempotent_on_fixtures():
    blob = "\n".join([f"key={AWS_KEY}", JWT, PEM, K8S_SECRET_YAML, f"aws_secret_access_key: {AWS_SECRET}",
                      "postgres://app:S3cretPassw0rd!@db:5432/x"])
    once = redact(blob)
    assert redact(once) == once
    big = "a" * 50_000 + blob + "b" * 50_000
    once = redact(big, max_chars=20_000)
    assert redact(once, max_chars=20_000) == once


_fragments = st.sampled_from([AWS_KEY, JWT, PEM, K8S_SECRET_YAML, "password=" + AWS_SECRET, "plain log line",
                              "token: required", "ghp_" + "A" * 36, "\n", " ", "[REDACTED:jwt]", "kind: Secret"])


@hsettings(max_examples=150, deadline=None)
@given(st.lists(st.one_of(_fragments, st.text(max_size=40)), max_size=12))
def test_idempotence_property(parts):
    text = " ".join(parts)
    once = redact(text)
    assert redact(once) == once
    for s in (AWS_KEY, JWT):
        if s in text:
            assert s not in once


def test_redact_obj_nested():
    obj = {"cmd": f"curl -H 'Authorization: Bearer {JWT}'", "n": 3, "list": [AWS_KEY, {"x": PEM}]}
    out = json.dumps(redact_obj(obj))
    _assert_clean(out, "obj")
    assert '"n": 3' in out


def test_fails_closed_with_metric(monkeypatch, caplog):
    metrics.reset()

    def broken(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(redaction, "_redact", broken)
    with caplog.at_level(logging.ERROR):
        out = redact(f"key={AWS_KEY}")
    assert AWS_KEY not in out and out == redaction.REDACTION_FAILED
    assert metrics.get("redaction_failures") == 1
    monkeypatch.undo()
    assert redact(out) == out                    # the placeholder is stable under re-redaction
    assert AWS_KEY not in caplog.text            # the failure log never carries the content


def test_redaction_metrics_per_rule():
    metrics.reset()
    redact(f"{AWS_KEY} {JWT}")
    assert metrics.get("redactions", rule="aws-access-token") == 1
    assert metrics.get("redactions", rule="jwt") == 1


# --- end to end through the gateway: model input, DB rows, logs ---------------------------
class SecretProvider:
    name = "secrets"

    def __init__(self):
        self.tools = [ToolSpec("k8s_get", "k8s", {"type": "object", "properties": {"kind": {"type": "string"}}},
                               "runtime_state"),
                      ToolSpec("dump", "big", {"type": "object", "properties": {}}, "logs")]

    async def call(self, tool, args, ctx):
        if tool == "k8s_get":
            return ToolResult(K8S_SECRET_YAML + f"\nAKID {AWS_KEY}\n{JWT}\n{PEM}")
        filler = "INFO request ok id=log-{}\n"
        body = "".join(filler.format(i) for i in range(30_000))
        return ToolResult(body + f"aws_secret_access_key={AWS_SECRET}\n{PEM}\n{JWT}\n" + body)


async def test_end_to_end_no_secret_in_model_input_db_or_logs(db, journal, caplog):
    llm = FakeLLM(responder=lambda req: text_response("summary of output"))
    gw = Gateway(ProviderRegistry([SecretProvider()]), llm, db, Settings())
    ctx = CallContext(run_id=9, incident_id=9, agent_id="sa_1", role="state_inspector", db=db, journal=journal)
    with caplog.at_level(logging.DEBUG):
        small = await gw.call(ctx, "k8s_get", {"kind": "secret", "note": f"bearer {JWT}"})
        big = await gw.call(ctx, "dump", {})
        await gw.call(ctx, "k8s_get", {"kind": "secret", "note": f"bearer {JWT}"})   # cache hit path
    _assert_clean(small.content, "model input (small)")
    _assert_clean(big.content, "model input (big)")
    for c in llm.calls:
        _assert_clean(c.system + "".join(m.content for m in c.messages), "summariser input")
    assert llm.calls, "large output should have been summarised"
    for table in ("tool_calls", "tool_cache", "run_events"):
        rows = await db.fetch(f"SELECT * FROM {table}")
        _assert_clean(json.dumps([dict(r) for r in rows], default=str), table)
    _assert_clean(caplog.text, "logs")


@pytest.mark.parametrize("rule", ["github-pat", "slack-token", "stripe-access-token", "url-credentials"])
def test_public_ruleset_samples(rule):
    samples = {
        "github-pat": "ghp_" + _rand(string.ascii_letters + string.digits, 36),
        "slack-token": "xoxb-" + _rand(string.digits, 12) + "-" + _rand(string.digits, 12) + "-" + _rand(string.ascii_letters, 24),
        "stripe-access-token": "sk_live_" + _rand(string.ascii_letters + string.digits, 24),
        "url-credentials": "postgres://app:" + _rand(string.ascii_letters + string.digits, 16) + "@db:5432/x",
    }
    out = redact(f"value {samples[rule]} end")
    assert f"[REDACTED:{rule}]" in out


def test_redact_obj_fails_closed_when_both_paths_break(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(redaction, "_redact_obj", broken)
    monkeypatch.setattr(redaction, "_redact", broken)
    out = json.dumps(redact_obj({"log": f"token {AWS_KEY}", "rows": [f"x {JWT}"]}))
    assert AWS_KEY not in out and JWT not in out and "redaction-error" in out

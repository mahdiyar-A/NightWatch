"""Deterministic secret redaction. No LLM is ever involved.

Secrets are found by the rules in `secret_rules.yaml` (largely the Gitleaks default ruleset,
see that file), an entropy gate on generic `key=value` matches, and a structural rule for
Kubernetes Secret `data:`/`stringData:` blocks. Each secret becomes `[REDACTED:<rule>]`.
Encoded views (JSON-unescaped, URL-decoded, base64-decoded) are scanned with the same rules
and mapped back; `redact_obj` also redacts values by their key name (see there).

Properties:
* idempotent: `redact(redact(x)) == redact(x)` (placeholders are never matched again);
* size-capped: at most `max_chars` (+ an overlap window) is scanned; text past the cut is
  dropped, and a secret that straddles the cut is found inside the overlap window and
  replaced whole, so not even its prefix survives;
* FAIL CLOSED: an internal error replaces the whole text with `REDACTION_FAILED` and bumps the
  `redaction_failures` metric. A redactor bug costs one tool result, never a leaked secret: the
  model and the database see the placeholder, and the investigation carries on with the other
  results. One broken rule is skipped and counted while the remaining rules still run.

Applied at three hooks: gateway output, before DB persistence of messages, and before
stored transcripts (`redact` / `redact_obj` are the public entry points).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, unquote_plus

import yaml

from .. import metrics

log = logging.getLogger("nightwatch.safety.redaction")

PLACEHOLDER_PREFIX = "[REDACTED:"
# Longest secret we expect to straddle the scan cut (a 4096-bit PEM key is ~3.3k chars).
OVERLAP_CHARS = 8192
_TRUNC_NOTE = "\n[... {n} more chars dropped past the redaction scan limit]"
_RULES_FILE = Path(__file__).with_name("secret_rules.yaml")


@dataclass(frozen=True)
class SecretRule:
    id: str
    regex: re.Pattern[str]
    group: int = 0
    keywords: tuple[str, ...] = ()
    entropy: float | None = None


def shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    n = len(value)
    return -sum((c / n) * math.log2(c / n) for c in Counter(value).values())


def load_rules(path: Path = _RULES_FILE) -> list[SecretRule]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rules: list[SecretRule] = []
    for r in data.get("rules", []):
        rules.append(SecretRule(
            id=str(r["id"]), regex=re.compile(r["regex"]), group=int(r.get("group", 0)),
            keywords=tuple(str(k).lower() for k in r.get("keywords", []) or []),
            entropy=float(r["entropy"]) if r.get("entropy") is not None else None))
    return rules


_rules: list[SecretRule] | None = None
_rules_lock = threading.Lock()


def _get_rules() -> list[SecretRule]:
    global _rules
    with _rules_lock:
        if _rules is None:
            _rules = load_rules()
        return _rules


# --- Kubernetes Secret objects (`kubectl get secret -o yaml|json`) --------------------------
_K8S_SECRET_KIND = re.compile(r'kind:\s*Secret(?:List)?\b|\\?"kind\\?"\s*:\s*\\?"Secret(?:List)?\\?"')
_YAML_DATA_BLOCK = re.compile(r"^(\s*)(?:data|stringData):\s*$")
_YAML_KV = re.compile(r"^(\s*)[^:\s][^:]*:[ \t]*(\S.*?)\s*$")
_JSON_DATA_BLOCK = re.compile(r'(\\?")(?:data|stringData)\1\s*:\s*\{([^{}]*)\}')
_JSON_KV = re.compile(r'(\\?")[^"\\]+\1\s*:\s*\1([^"\\]+)\1')
_BLOCK_SCALAR = ("|", ">", "|-", ">-", "|+", ">+")
K8S_RULE = "k8s-secret-data"


def _k8s_secret_spans(text: str) -> list[tuple[int, int, str]]:
    if not _K8S_SECRET_KIND.search(text):
        return []
    spans: list[tuple[int, int, str]] = []
    pos = 0
    block_indent: int | None = None      # inside `data:`; keys are indented deeper than this
    scalar_indent: int | None = None     # inside a `key: |` multi-line value
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        indent = len(body) - len(body.lstrip())
        if scalar_indent is not None:
            if body.strip() and indent <= scalar_indent:
                scalar_indent = None
            elif body.strip():
                spans.append((pos + indent, pos + len(body), K8S_RULE))
                pos += len(line)
                continue
        m = _YAML_DATA_BLOCK.match(body)
        if m:
            block_indent = len(m.group(1))
        elif block_indent is not None and body.strip():
            if indent <= block_indent:
                block_indent = None
            else:
                kv = _YAML_KV.match(body)
                if kv:
                    val = kv.group(2)
                    if val in _BLOCK_SCALAR:
                        scalar_indent = len(kv.group(1))
                    elif not val.startswith(PLACEHOLDER_PREFIX):
                        spans.append((pos + kv.start(2), pos + kv.end(2), K8S_RULE))
        pos += len(line)
    for block in _JSON_DATA_BLOCK.finditer(text):
        inner_start = block.start(2)
        for kv in _JSON_KV.finditer(block.group(2)):
            if not kv.group(2).startswith(PLACEHOLDER_PREFIX):
                spans.append((inner_start + kv.start(2), inner_start + kv.end(2), K8S_RULE))
    return spans


# --- core -----------------------------------------------------------------------------------
def find_secrets(text: str) -> list[tuple[int, int, str]]:
    """Non-overlapping (start, end, rule_id) spans, sorted by start."""
    lower = text.lower()
    spans: list[tuple[int, int, str]] = []
    for rule in _get_rules():
        if rule.keywords and not any(k in lower for k in rule.keywords):
            continue
        try:
            for m in rule.regex.finditer(text):
                s, e = m.span(rule.group)
                if s < 0 or s == e:
                    continue
                value = text[s:e]
                if PLACEHOLDER_PREFIX in value:        # already redacted -> idempotence
                    continue
                if rule.entropy is not None and shannon_entropy(value) < rule.entropy:
                    continue
                spans.append((s, e, rule.id))
        except Exception:
            # One broken rule must not disable the others (per-rule fail open, counted).
            metrics.inc("redaction_rule_errors", rule=rule.id)
            log.warning("redaction rule %s failed", rule.id)
    spans.extend(_k8s_secret_spans(text))
    spans.sort()
    merged: list[tuple[int, int, str]] = []
    for s, e, rid in spans:
        if merged and s < merged[-1][1]:
            ps, pe, prid = merged[-1]
            merged[-1] = (ps, max(pe, e), prid)
        else:
            merged.append((s, e, rid))
    return merged


# --- encoded views ---------------------------------------------------------------------------
# A secret can sit behind an encoding the rules do not read through: a JSON log line embedded in
# a JSON string (`\"password\": \"x\"`), a URL-encoded query (`password%3Dx`) or a base64 blob.
# Each view is scanned with the same rules; a secret found there is mapped back to the original
# text by searching for its encoded forms (or, for base64, by redacting the whole blob).
_URL_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_B64_TOKEN = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{24,4096}={0,2}(?![A-Za-z0-9+/=_-])")
_MAX_B64_TOKENS = 200
_MAX_UNESCAPE_ROUNDS = 3
B64_RULE = "base64-wrapped-secret"


def _json_unescape(text: str) -> str:
    out = text
    for _ in range(_MAX_UNESCAPE_ROUNDS):
        nxt = out.replace('\\\\', '\x00').replace('\\"', '"').replace('\\/', '/').replace('\x00', '\\')
        if nxt == out:
            break
        out = nxt
    return out


def _encoded_forms(value: str) -> set[str]:
    forms = {value, json.dumps(value)[1:-1], quote(value, safe=""), quote_plus(value), quote(value, safe="/:@")}
    forms.add("".join("%%%02X" % b for b in value.encode("utf-8", "replace")))   # every character percent-encoded
    esc = value
    for _ in range(_MAX_UNESCAPE_ROUNDS):
        esc = json.dumps(esc)[1:-1]
        forms.add(esc)
    return {f for f in forms if len(f) >= 6}


def _view_spans(text: str) -> list[tuple[int, int, str]]:
    views: list[str] = []
    if "\\" in text:
        views.append(_json_unescape(text))
    if _URL_ESCAPE.search(text):
        views.append(unquote_plus(text))
        if "\\" in text:
            views.append(unquote_plus(_json_unescape(text)))
    spans: list[tuple[int, int, str]] = []
    for view in views:
        for s, e, rid in find_secrets(view):
            for form in _encoded_forms(view[s:e]):
                for m in re.finditer(re.escape(form), text, re.IGNORECASE if "%" in form else 0):
                    spans.append((m.start(), m.end(), rid))
    for n, m in enumerate(_B64_TOKEN.finditer(text)):
        if n >= _MAX_B64_TOKENS:
            break
        decoded = _b64_text(m.group(0))
        if decoded and (find_secrets(decoded) or _view_spans_light(decoded)):
            spans.append((m.start(), m.end(), B64_RULE))
    return spans


def _view_spans_light(decoded: str) -> bool:
    return "\\" in decoded and bool(find_secrets(_json_unescape(decoded)))


def _b64_text(token: str) -> str | None:
    raw = token.rstrip("=")
    if len(raw) % 4 == 1:
        return None
    padded = raw + "=" * (-len(raw) % 4)
    try:
        data = (base64.urlsafe_b64decode(padded) if ("-" in raw or "_" in raw) else base64.b64decode(padded, validate=True))
        text = data.decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    printable = sum(1 for c in text if c.isprintable() or c in "\r\n\t")
    return text if text and printable / len(text) > 0.95 else None


def _all_secrets(text: str) -> list[tuple[int, int, str]]:
    spans = find_secrets(text)
    try:
        extra = _view_spans(text)
    except Exception:
        metrics.inc("redaction_rule_errors", rule="encoded-views")
        log.warning("redaction of encoded views failed")
        extra = []
    if not extra:
        return spans
    merged: list[tuple[int, int, str]] = []
    for s, e, rid in sorted(spans + extra):
        if PLACEHOLDER_PREFIX in text[s:e]:
            continue
        if merged and s < merged[-1][1]:
            ps, pe, prid = merged[-1]
            merged[-1] = (ps, max(pe, e), prid)
        else:
            merged.append((s, e, rid))
    return merged


def _redact(text: str, max_chars: int | None) -> str:
    cut = len(text)
    scan = text
    if max_chars is not None and len(text) > max_chars + OVERLAP_CHARS:
        cut = max_chars
        scan = text[:max_chars + OVERLAP_CHARS]   # overlap: catch a secret straddling the cut
    out: list[str] = []
    last = 0
    for s, e, rid in _all_secrets(scan):
        if s >= cut:
            break
        out.append(text[last:s])
        out.append(f"{PLACEHOLDER_PREFIX}{rid}]")
        metrics.inc("redactions", rule=rid)
        last = e
        cut = max(cut, e)                          # never emit part of a straddling secret
    out.append(text[last:cut])
    if cut < len(text):
        out.append(_TRUNC_NOTE.format(n=len(text) - cut))
    return "".join(out)


REDACTION_FAILED = PLACEHOLDER_PREFIX + "redaction-error] (content withheld: the redactor failed on it)"


def redact(text: Any, max_chars: int | None = None) -> str:
    """Replace secrets with `[REDACTED:<rule>]`. Never raises (fails closed, see module doc)."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    try:
        return _redact(text, max_chars)
    except Exception:
        # FAIL CLOSED (see module docstring). Never log the text itself.
        metrics.inc("redaction_failures")
        log.error("redaction failed; content withheld (fail-closed), chars=%d", len(text))
        return REDACTION_FAILED


def redact_obj(obj: Any) -> Any:
    """Redact every string inside a JSON-like structure (dict keys are kept as-is).

    Values are also judged by their KEY, which a per-string scan never sees: a string under a
    credential-named key (`password`, `api_token`, `DB_PASS`, `Authorization`, ...) and the
    `value` of a `{"name": <credential-named>, "value": ...}` pair (Kubernetes env, Helm values)
    become `[REDACTED:sensitive-key]` whatever they look like. Never raises: a structural failure falls back to
    per-string redaction, which itself fails closed."""
    try:
        return _redact_obj(obj, 0)
    except Exception:
        metrics.inc("redaction_failures")
        log.error("structural redaction failed; falling back to per-string redaction")
        return _redact_strings(obj)


KEY_RULE = "sensitive-key"
_MAX_DEPTH = 64
# Credential-ish key names. `pass` matches DB_PASS / SMTP_PASS; the exclusions keep references,
# counters and metadata (`secret_name`, `max_tokens`, `token_count`, `key_id`) readable.
_SENSITIVE_KEY = re.compile(
    r"(?i)(?:(?<![a-z])pass(?:wd|word|phrase)?(?![a-z])|passwd|password|passphrase|pwd|secret|token|"
    r"api[_-]?key|apikey|access[_-]?key|private[_-]?key|client[_-]?secret|credentials?|creds|authorization|"
    r"(?<![a-z])auth(?![a-z])|cookie|session[_-]?id|(?<![a-z])dsn(?![a-z])|conn(?:ection)?[_-]?str(?:ing)?|"
    r"database[_-]?url|db[_-]?url|signing[_-]?key|encryption[_-]?key|webhook[_-]?url|cert(?:ificate)?[_-]?key)")
_NOT_SENSITIVE_KEY = re.compile(
    r"(?i)(?:^|[_.-])(?:name|names|ref|refs|id|ids|type|types|kind|count|counts|ttl|ttl_s|limit|max|min|len|"
    r"length|path|file|header|field|version|policy|rule|rule_id|hash|expires?|expiry|expires_at|ttl|scope|"
    r"scopes|status|mode|source|provider|tokens|usage|enabled|required|hint)$|^(?:max|min|num|n)[_-]")


def _sensitive_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_KEY.search(key)) and not _NOT_SENSITIVE_KEY.search(key)


def _mask(value: Any) -> Any:
    if isinstance(value, str) and value and not value.startswith(PLACEHOLDER_PREFIX):
        metrics.inc("redactions", rule=KEY_RULE)
        return f"{PLACEHOLDER_PREFIX}{KEY_RULE}]"
    return value


def _redact_obj(obj: Any, depth: int) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if depth > _MAX_DEPTH:
        return _redact_strings(obj)
    if isinstance(obj, dict):
        name = obj.get("name", obj.get("Name", obj.get("key")))
        named_secret = isinstance(name, str) and _sensitive_key(name)
        out = {}
        for k, v in obj.items():
            if _sensitive_key(k) and isinstance(v, str):
                out[k] = _mask(v)
            elif named_secret and k in ("value", "Value") and isinstance(v, str):
                out[k] = _mask(v)
            else:
                out[k] = _redact_obj(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact_obj(v, depth + 1) for v in obj]
    return obj


def _redact_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _redact_strings(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_redact_strings(v) for v in obj]
    return obj

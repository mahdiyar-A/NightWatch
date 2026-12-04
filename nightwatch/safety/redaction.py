"""Deterministic secret redaction. No LLM is ever involved.

Secrets are found by the rules in `secret_rules.yaml` (largely the Gitleaks default ruleset,
see that file), an entropy gate on generic `key=value` matches, and a structural rule for
Kubernetes Secret `data:`/`stringData:` blocks. Each secret becomes `[REDACTED:<rule>]`.

Properties:
* idempotent: `redact(redact(x)) == redact(x)` (placeholders are never matched again);
* size-capped: at most `max_chars` (+ an overlap window) is scanned; text past the cut is
  dropped, and a secret that straddles the cut is found inside the overlap window and
  replaced whole, so not even its prefix survives;
* FAIL OPEN: an internal error returns the input (cut to `max_chars`) and bumps the
  `redaction_failures` metric. Redaction is defence in depth behind read-only tools and
  scoped access; refusing every tool result on a redactor bug would blind the investigation,
  so availability wins here, loudly.

Applied at three hooks: gateway output, before DB persistence of messages, and before
stored transcripts (`redact` / `redact_obj` are the public entry points).
"""
from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


def _redact(text: str, max_chars: int | None) -> str:
    cut = len(text)
    scan = text
    if max_chars is not None and len(text) > max_chars + OVERLAP_CHARS:
        cut = max_chars
        scan = text[:max_chars + OVERLAP_CHARS]   # overlap: catch a secret straddling the cut
    out: list[str] = []
    last = 0
    for s, e, rid in find_secrets(scan):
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


def redact(text: Any, max_chars: int | None = None) -> str:
    """Replace secrets with `[REDACTED:<rule>]`. Never raises (fails open, see module doc)."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    try:
        return _redact(text, max_chars)
    except Exception:
        # FAIL OPEN (deliberate, see module docstring). Never log the text itself.
        metrics.inc("redaction_failures")
        log.error("redaction failed; passing text through unredacted (fail-open), chars=%d", len(text))
        return text if max_chars is None else text[:max_chars]


def redact_obj(obj: Any) -> Any:
    """Redact every string inside a JSON-like structure (dict keys are kept as-is)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj

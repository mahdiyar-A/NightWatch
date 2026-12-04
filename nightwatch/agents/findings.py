"""Findings contract (P5): one document per investigator = YAML frontmatter + four sections.

The validator is deterministic code, not a prompt: the model gets the exact error text back and
may correct itself a bounded number of times. Run/incident ids are injected by the runtime and
never appear in the model-facing template; any id the model writes is discarded, so a model
cannot attach its finding to another incident by fabricating one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

import yaml

from ..models import FINDING_STATUSES, FINDING_STRENGTHS
from ..util import split_frontmatter

REQUIRED_KEYS = ("agent_id", "purpose", "status", "tools_used", "citations",
                 "self_assessed_strength", "follow_ups_suggested")
LIST_KEYS = ("tools_used", "citations", "follow_ups_suggested")
REQUIRED_SECTIONS = ("Summary", "Evidence", "Reasoning", "What I ruled out")
RUNTIME_KEYS = ("run_id", "incident_id")       # owned by the runtime, stripped from model output
STUB_ERROR_MAX = 500

# What a model may claim for itself. timeout/cancelled are decided by the runtime only.
MODEL_STATUSES = frozenset({"succeeded", "inconclusive", "failed"})

FINDINGS_TEMPLATE = """\
---
agent_id: <your agent id>
purpose: <one line: what you were asked to find out>
status: succeeded | inconclusive | failed
tools_used: [<tool names you called>]
citations: [<record ids copied from tool results>]
self_assessed_strength: strong | moderate | weak | inconclusive
follow_ups_suggested: [<short strings; may be empty>]
---
## Summary
<2-4 sentences: what you found>
## Evidence
<each fact with the record id it came from>
## Reasoning
<how the evidence supports your conclusion>
## What I ruled out
<hypotheses you checked and why they do not hold>
"""


class FindingsError(ValueError):
    """Validation failure; str(e) is the exact text returned to the model."""


@dataclass
class ParsedFinding:
    meta: dict[str, Any]                  # normalized frontmatter (lists of str, ids stripped)
    body: str                             # everything after the frontmatter
    status: str = ""
    strength: str = ""
    citations: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)


def storage_uri(run_id: int, wave: int, agent_id: str) -> str:
    return f"db://findings/{run_id}/{wave}/{agent_id}"


def one_line(text: Any, limit: int = STUB_ERROR_MAX) -> str:
    """Collapse to a single line and truncate (used for stub error text)."""
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def _unfence(text: str) -> str:
    """Models sometimes wrap the whole document in a ``` fence; accept that."""
    t = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿").strip()
    if t.startswith("```"):
        lines = t.split("\n")
        if len(lines) >= 2 and lines[-1].strip() == "```":
            t = "\n".join(lines[1:-1]).strip()
    return t


def _scalar_list(name: str, value: Any, errors: list[str]) -> list[str]:
    if not isinstance(value, list):
        errors.append(f"`{name}` must be a YAML list (got {type(value).__name__})")
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, (str, int, float)) and not isinstance(item, bool):
            s = str(item).strip()
            if s:
                out.append(s)
        else:
            errors.append(f"`{name}` items must be plain strings (got {type(item).__name__})")
            break
    return out


def _sections(body: str) -> set[str]:
    found: set[str] = set()
    for line in body.split("\n"):
        s = line.strip()
        if s.startswith("##") and not s.startswith("###"):
            found.add(s[2:].strip())
    return found


def validate_findings(text: str, *, allowed_statuses: Iterable[str] | None = None) -> ParsedFinding:
    """Parse and validate a findings document; raise FindingsError listing every problem found."""
    allowed = frozenset(allowed_statuses) if allowed_statuses is not None else FINDING_STATUSES
    if not isinstance(text, str) or not text.strip():
        raise FindingsError("findings document is empty; use the template exactly")
    split = split_frontmatter(_unfence(text))
    if split is None:
        raise FindingsError("missing YAML frontmatter: the document must start with a `---` line and "
                            "close the header with another `---` line")
    header, body = split
    try:
        meta = yaml.safe_load(header)
    except yaml.YAMLError as e:
        raise FindingsError(f"frontmatter is not valid YAML: {one_line(e, 200)}") from None
    if not isinstance(meta, dict):
        raise FindingsError("frontmatter must be a YAML mapping of `key: value` lines")

    errors: list[str] = []
    for key in REQUIRED_KEYS:
        if key not in meta or meta[key] is None:
            errors.append(f"missing required frontmatter key `{key}`")
    for key in ("agent_id", "purpose"):
        if key in meta and meta[key] is not None and not (isinstance(meta[key], str) and meta[key].strip()):
            errors.append(f"`{key}` must be a non-empty string")

    lists = {k: _scalar_list(k, meta[k], errors) for k in LIST_KEYS if meta.get(k) is not None}

    status = meta.get("status")
    # Model-written YAML can put a mapping or list where a word belongs; those are unhashable, so check the type
    # first and report a correctable validation error instead of crashing.
    if status is not None and (not isinstance(status, str) or status not in allowed):
        errors.append(f"`status` must be one of {sorted(allowed)} (got {status!r})")
    strength = meta.get("self_assessed_strength")
    if strength is not None and (not isinstance(strength, str) or strength not in FINDING_STRENGTHS):
        errors.append(f"`self_assessed_strength` must be one of {sorted(FINDING_STRENGTHS)} (got {strength!r})")
    if strength in ("strong", "moderate") and "citations" in lists and not lists["citations"]:
        errors.append(f"`self_assessed_strength: {strength}` requires at least one citation (a record id "
                      "copied from a tool result); lower the strength or cite evidence")

    present = _sections(body)
    for title in REQUIRED_SECTIONS:
        if title not in present:
            errors.append(f"missing required section `## {title}`")

    if errors:
        raise FindingsError("; ".join(errors))

    norm = dict(meta)
    for key in RUNTIME_KEYS:                       # model-supplied ids are ignored, never trusted
        norm.pop(key, None)
    norm.update(lists)
    return ParsedFinding(meta=norm, body=body.lstrip("\n"), status=str(status), strength=str(strength),
                         citations=lists["citations"], tools_used=lists["tools_used"])


def render_document(meta: dict[str, Any], body: str) -> str:
    head = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False, width=120)
    return f"---\n{head}---\n{body.strip(chr(10))}\n"


def finalize_document(parsed: ParsedFinding, *, run_id: int, incident_id: int, agent_id: str,
                      tools_used: list[str] | None = None) -> str:
    """The stored document: runtime ids first, agent id forced to the real one, tools_used replaced
    by what the runtime actually observed (ground truth beats self-report)."""
    meta = {k: v for k, v in parsed.meta.items() if k not in RUNTIME_KEYS}
    meta["agent_id"] = agent_id
    if tools_used is not None:
        meta["tools_used"] = list(tools_used)
    return render_document({"run_id": run_id, "incident_id": incident_id, **meta}, parsed.body)


def make_stub(*, run_id: int, incident_id: int, agent_id: str, purpose: str, status: str, error: str,
              tools_used: list[str] | None = None) -> str:
    """Same shape as a real finding, strength inconclusive, no citations; passes validate_findings."""
    err = one_line(error) or "no error text"
    meta = {
        "run_id": run_id, "incident_id": incident_id, "agent_id": agent_id,
        "purpose": one_line(purpose, 300) or "(not stated)", "status": status,
        "tools_used": list(tools_used or []), "citations": [],
        "self_assessed_strength": "inconclusive",
        "follow_ups_suggested": ["Re-run this branch or check it manually; this investigator produced no finding."],
    }
    body = (f"## Summary\nNo finding was produced by this investigator ({status}): {err}\n"
            "## Evidence\nNone recorded.\n"
            "## Reasoning\nThe branch ended before a validated finding was written, so no conclusion is drawn.\n"
            "## What I ruled out\nNothing; treat this branch as not checked.\n")
    return render_document(meta, body)

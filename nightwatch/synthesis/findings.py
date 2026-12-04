"""Stored findings -> prompt text. Synthesis reads the DATABASE (rows + bodies), never live agent memory,
so a crashed or restarted run synthesizes from exactly what was persisted.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import yaml

from ..agents.contracts import AgentEnv, FindingRef
from ..util import split_frontmatter

log = logging.getLogger("nightwatch.synthesis")

STRENGTH_RANK = {"strong": 3, "moderate": 2, "weak": 1}
USABLE_STRENGTHS = frozenset(STRENGTH_RANK)
BAD_STATUSES = frozenset({"failed", "timeout", "cancelled", "inconclusive", "running"})
SEP = "\n\n"


def strength_rank(s: str | None) -> int:
    return STRENGTH_RANK.get(s or "", 0)


def one_line(text: Any, limit: int = 300) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


@dataclass
class StoredFinding:
    agent_id: str
    role: str
    wave: int
    status: str
    strength: str | None = None
    purpose: str = ""
    citations: list[str] = field(default_factory=list)
    error_message: str | None = None
    body: str | None = None              # raw stored document (frontmatter + sections) or None
    body_error: str | None = None        # why the body could not be loaded

    @property
    def usable(self) -> bool:
        """A branch that produced a real, graded conclusion."""
        return self.status == "succeeded" and self.strength in USABLE_STRENGTHS

    @property
    def text(self) -> str:
        """Body without frontmatter (the header line already carries the metadata)."""
        if not self.body:
            return ""
        parts = split_frontmatter(self.body)
        return (parts[1] if parts else self.body).strip()

    def section(self, name: str) -> str:
        return extract_section(self.text, name)

    def follow_ups(self) -> list[str]:
        if not self.body:
            return []
        parts = split_frontmatter(self.body)
        if not parts:
            return []
        try:
            meta = yaml.safe_load(parts[0])
        except Exception:
            return []
        items = meta.get("follow_ups_suggested") if isinstance(meta, dict) else None
        return [one_line(x, 200) for x in items if isinstance(x, (str, int, float))] if isinstance(items, list) else []

    @classmethod
    def from_ref(cls, ref: FindingRef) -> "StoredFinding":
        return cls(ref.agent_id, ref.role, ref.wave, ref.status, ref.strength, "", list(ref.citations or []),
                   ref.error_message, None, "no stored body (built from in-memory reference)")


def extract_section(text: str, name: str) -> str:
    """Body of a `## <name>` section (case-insensitive, up to the next `## `); '' if absent."""
    out: list[str] = []
    inside = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("## "):
            if inside:
                break
            inside = stripped[3:].strip().lower() == name.lower()
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


async def load_findings(env: AgentEnv) -> list[StoredFinding]:
    """All stored findings of this run, ordered by wave. Bodies are fetched in parallel with
    return_exceptions=True: one unreadable body must not hide the other branches."""
    rows = await env.db.fetch(
        "SELECT agent_id, role, wave, purpose, status, strength, storage_uri, error_message, citations "
        "FROM findings WHERE run_id=$1 ORDER BY wave, id", env.run_id)
    results = await asyncio.gather(*[
        env.db.load_blob(r["storage_uri"]) if r["storage_uri"] else _none() for r in rows], return_exceptions=True)
    out: list[StoredFinding] = []
    for r, res in zip(rows, results):
        body, err = None, None
        if isinstance(res, BaseException):
            err = f"{type(res).__name__}: {res}"
        elif res is None:
            err = "no stored body" if not r["storage_uri"] else "body missing from blob store"
        else:
            body = res
        cites = r["citations"] if isinstance(r["citations"], list) else []
        out.append(StoredFinding(r["agent_id"], r["role"], r["wave"], r["status"], r["strength"], r["purpose"] or "",
                                 [str(c) for c in cites], r["error_message"], body, err))
    return out


async def _none() -> None:
    return None


def _header(f: StoredFinding) -> str:
    cites = ", ".join(f.citations) if f.citations else "none"
    return (f"### [wave {f.wave}] {f.agent_id} ({f.role}) status={f.status} strength={f.strength or 'n/a'}\n"
            f"citations: {cites}" + (f"\npurpose: {one_line(f.purpose, 200)}" if f.purpose else ""))


def stanza(f: StoredFinding, *, with_body: bool = True) -> str:
    """One finding as prompt text. A row with a status but no body still gets a stanza so the lead
    sees that the branch ran."""
    head = _header(f)
    if f.body is None:
        reason = f.body_error or f.error_message or "unknown"
        extra = f" error: {one_line(f.error_message, 200)}" if f.error_message and f.error_message not in reason else ""
        return f"{head}\nbody unavailable ({one_line(reason, 200)}){extra}"
    if not with_body:
        summary = one_line(f.section("Summary") or f.text, 240)
        return f"{head}\n[body omitted for size] {summary}"
    return f"{head}\n{f.text}"


def render_findings(findings: list[StoredFinding], cap: int) -> tuple[str, list[str]]:
    """Findings text of at most `cap` characters. Over the cap, drop the weakest and oldest first:
    first reduce a finding to its header + summary (citations are kept), then, only if that is still too
    long, omit whole stanzas. Returns (text, ids of findings that were reduced or omitted)."""
    order = sorted(range(len(findings)), key=lambda i: (strength_rank(findings[i].strength), findings[i].wave, i))
    full = [stanza(f) for f in findings]
    compact = [stanza(f, with_body=False) for f in findings]
    mode = ["full"] * len(findings)

    def total() -> int:
        parts = [full[i] if m == "full" else compact[i] for i, m in enumerate(mode) if m != "omit"]
        return len(SEP.join(parts))

    for i in order:
        if total() <= cap:
            break
        mode[i] = "compact"
    for i in order:
        if total() <= cap:
            break
        mode[i] = "omit"
    parts = [full[i] if m == "full" else compact[i] for i, m in enumerate(mode) if m != "omit"]
    reduced = [findings[i].agent_id for i, m in enumerate(mode) if m != "full"]
    omitted = [findings[i].agent_id for i, m in enumerate(mode) if m == "omit"]
    if omitted:
        parts.append(f"[omitted for size: {', '.join(omitted)}]")
    text = SEP.join(parts)
    if len(text) > cap:                       # last resort, so the cap is a hard guarantee
        marker = "\n[truncated]"
        text = text[: max(0, cap - len(marker))] + marker
        text = text[:cap]
    return text, reduced

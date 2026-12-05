"""Role registry: investigator roles are markdown files with YAML frontmatter (nightwatch/roles/*.md).

A bad file is skipped with a warning and never takes the registry down: one typo in one role must not
leave the system with no investigators (fail open for roles; the triage layer falls back to `generalist`).
"""
from __future__ import annotations

import os

import logging
from pathlib import Path
from typing import Any, Iterable

import yaml

from ..util import split_frontmatter
from .contracts import Role

log = logging.getLogger("nightwatch.roles")

REQUIRED_ROLE_KEYS = ("name", "description", "tools", "max_turns", "max_seconds", "rank")
ROLES_DIR = Path(__file__).resolve().parent.parent / "roles"
MAX_TURNS_CEILING = 100
MAX_SECONDS_CEILING = 3600
FALLBACK_ROLE = "generalist"


def _pos_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def parse_role(text: str, source: str = "<role>") -> Role:
    """Parse one role document; raise ValueError (with the reason) when it is unusable."""
    split = split_frontmatter(text.replace("\r\n", "\n"))
    if split is None:
        raise ValueError("no YAML frontmatter")
    header, body = split
    try:
        meta = yaml.safe_load(header)
    except yaml.YAMLError as e:
        raise ValueError(f"invalid YAML: {' '.join(str(e).split())[:160]}") from None
    if not isinstance(meta, dict):
        raise ValueError("frontmatter is not a mapping")
    missing = [k for k in REQUIRED_ROLE_KEYS if k not in meta or meta[k] is None]
    if missing:
        raise ValueError(f"missing keys: {', '.join(missing)}")
    name = meta["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    tools = meta["tools"]
    if not isinstance(tools, list) or not all(isinstance(t, str) and t.strip() for t in tools):
        raise ValueError("tools must be a list of capability tags")
    turns, secs, prio = _pos_int(meta["max_turns"]), _pos_int(meta["max_seconds"]), meta["rank"]
    if turns is None or secs is None:
        raise ValueError("max_turns and max_seconds must be positive integers")
    if not isinstance(prio, int) or isinstance(prio, bool):
        raise ValueError("rank must be an integer")
    model = meta.get("model")
    return Role(name=name.strip(), description=str(meta["description"]).strip(),
                tools=tuple(t.strip() for t in tools), max_turns=min(turns, MAX_TURNS_CEILING),
                max_seconds=min(int(secs * _seconds_scale()), MAX_SECONDS_CEILING), rank=prio, body=body.strip(),
                model=model.strip() if isinstance(model, str) and model.strip() else None)


class FileRoleRegistry:
    """Implements contracts.RoleRegistry over a list of Role objects."""

    def __init__(self, roles: Iterable[Role] = ()):
        self._roles: dict[str, Role] = {}
        for r in roles:
            if r.name in self._roles:
                log.warning("duplicate role %r ignored", r.name)
                continue
            self._roles[r.name] = r

    @classmethod
    def from_dir(cls, directory: str | Path | None = None) -> "FileRoleRegistry":
        d = Path(directory) if directory is not None else ROLES_DIR
        roles: list[Role] = []
        try:
            files = sorted(d.glob("*.md"))
        except OSError as e:
            log.warning("cannot list role directory %s: %s", d, e)
            files = []
        for f in files:
            try:
                roles.append(parse_role(f.read_text(encoding="utf-8"), str(f)))
            except Exception as e:       # skip this file only; never the whole registry
                log.warning("skipping role file %s: %s", f.name, e)
        if not roles:
            log.warning("no usable roles found in %s", d)
        return cls(roles)

    def get(self, name: str) -> Role | None:
        return self._roles.get(name)

    def names(self) -> set[str]:
        return set(self._roles)

    def list_available_roles(self, available_capabilities: set[str]) -> list[Role]:
        """Roles whose tags are ALL available, ordered by rank then name.
        `generalist` is the universal fallback of triage, so it is offered whenever it has at least one
        usable tag: the runner intersects its tags with what exists and it degrades gracefully."""
        out = []
        for r in self._roles.values():
            tags = set(r.tools)
            if tags <= available_capabilities or (r.name == FALLBACK_ROLE and tags & available_capabilities):
                out.append(r)
        return sorted(out, key=lambda r: (r.rank, r.name))


def default_registry() -> FileRoleRegistry:
    return FileRoleRegistry.from_dir()


def _seconds_scale() -> float:
    """ROLE_SECONDS_SCALE (1 to 10): stretch every investigator's wall-clock limit, for slow free-tier models in the lab."""
    try:
        return max(1.0, min(10.0, float(os.getenv("ROLE_SECONDS_SCALE", "1") or 1)))
    except ValueError:
        return 1.0

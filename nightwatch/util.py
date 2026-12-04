from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def args_hash(tool: str, args: dict[str, Any]) -> str:
    return sha256_hex(f"{tool}:{canonical_json(args)}")


def hash_id(kind: str, value: Any) -> str:
    """Short stable id for structured logs (never log raw ids/payloads)."""
    return sha256_hex(f"{kind}:{value}")[:10]


def split_frontmatter(text: str) -> tuple[str, str] | None:
    """Linear-time split of a `---`-fenced YAML header from a markdown body (no regex)."""
    lines = text.split("\n")
    if not lines or lines[0].rstrip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            return "\n".join(lines[1:i]), "\n".join(lines[i + 1:])
    return None

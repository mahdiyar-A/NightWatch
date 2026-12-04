"""Static signature layer: known-dangerous shell patterns shipped as data (`signatures.yaml`)."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from .shell import split_command

_FILE = Path(__file__).with_name("signatures.yaml")


@dataclass(frozen=True)
class Signature:
    id: str
    category: str
    regex: re.Pattern[str]


def load_signatures(path: Path = _FILE) -> list[Signature]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    macros: dict[str, str] = data.get("macros", {}) or {}
    out: list[Signature] = []
    for s in data["signatures"]:
        pattern = str(s["regex"])
        for name, value in macros.items():
            pattern = pattern.replace("{" + name + "}", value)
        out.append(Signature(str(s["id"]), str(s.get("category", "")), re.compile(pattern, re.MULTILINE)))
    return out


_sigs: list[Signature] | None = None
_lock = threading.Lock()


def _get() -> list[Signature]:
    global _sigs
    with _lock:
        if _sigs is None:
            _sigs = load_signatures()
        return _sigs


def match_signature(command: str) -> Signature | None:
    """First signature matching the whole command or any atomic command inside it.

    Raises on internal errors; the pipeline turns that into a block (fail closed)."""
    texts = [command]
    for atom in split_command(command):
        texts.extend((atom.text, atom.raw))
    for sig in _get():
        for t in texts:
            if t and sig.regex.search(t):
                return sig
    return None

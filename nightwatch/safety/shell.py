"""Quote-aware shell splitter: every atomic command inside a compound expression.

Built on `bashlex` (a port of GNU bash's own parser), so quoting, `;`, `&&`, `||`, `|`,
subshells, `{ }` groups, loops and command substitutions (`$(...)` and backticks, nested to
any depth) are understood exactly as bash would. Constructs whose effective commands cannot
be read statically are returned as ONE opaque atom holding the whole string: heredocs and
here-strings (the body is fed to a program we cannot see into), process substitution, function
definitions, anything bashlex cannot parse. Callers must treat an opaque atom conservatively
(the org policy never allowlists one).
"""
from __future__ import annotations

from dataclasses import dataclass

import bashlex

_WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
_HEREDOC_REDIRECTS = {"<<", "<<-", "<<<"}
_HARMLESS_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
_SKIP = {"operator", "pipe", "reservedword"}


@dataclass(frozen=True)
class Atom:
    text: str                    # words joined by single spaces, quotes removed (bash semantics)
    raw: str                     # the source slice as written
    opaque: bool = False
    write_redirect: bool = False
    reason: str = ""             # why an atom is opaque


class _Opaque(Exception):
    pass


def _opaque(cmd: str, reason: str) -> list[Atom]:
    return [Atom(cmd, cmd, opaque=True, reason=reason)]


def split_command(cmd: str) -> list[Atom]:
    if not cmd or not cmd.strip():
        return []
    try:
        trees = bashlex.parse(cmd)
    except Exception:
        return _opaque(cmd, "unparseable")      # conservative fallback: the whole string
    atoms: list[Atom] = []
    try:
        for t in trees:
            _walk(t, cmd, atoms)
    except _Opaque as e:
        return _opaque(cmd, str(e))
    except Exception:
        return _opaque(cmd, "unparseable")
    return atoms


def _walk_word_parts(node, src: str, atoms: list[Atom]) -> None:
    for p in getattr(node, "parts", None) or []:
        if p.kind == "commandsubstitution":
            _walk(p.command, src, atoms)
        elif p.kind == "processsubstitution":
            raise _Opaque("process_substitution")
        else:
            _walk_word_parts(p, src, atoms)


def _walk(node, src: str, atoms: list[Atom]) -> None:
    kind = node.kind
    if kind in _SKIP:
        return
    if kind in ("list", "pipeline"):
        for p in node.parts:
            _walk(p, src, atoms)
    elif kind == "compound":
        for p in node.list:
            _walk(p, src, atoms)
        for r in getattr(node, "redirects", None) or []:
            if _is_write(r):
                s, e = node.pos
                atoms.append(Atom(src[s:e], src[s:e], write_redirect=True))
    elif kind in ("for", "if", "while", "until"):
        for p in node.parts:
            if p.kind == "word":
                _walk_word_parts(p, src, atoms)
            else:
                _walk(p, src, atoms)
    elif kind == "command":
        atoms.append(_command_atom(node, src, atoms))
    elif kind == "commandsubstitution":
        _walk(node.command, src, atoms)
    elif kind == "processsubstitution":
        raise _Opaque("process_substitution")
    else:                                         # function definitions, unknown node kinds
        raise _Opaque(f"unsupported_{kind}")


def _is_write(redirect) -> bool:
    if redirect.type in _HEREDOC_REDIRECTS:
        raise _Opaque("heredoc")
    if redirect.type not in _WRITE_REDIRECTS:
        return False
    target = redirect.output
    if isinstance(target, int):                   # fd duplication such as 2>&1
        return False
    return getattr(target, "word", "") not in _HARMLESS_TARGETS


def _command_atom(node, src: str, atoms: list[Atom]) -> Atom:
    words: list[str] = []
    write = False
    for p in node.parts:
        if p.kind in ("word", "assignment"):
            words.append(p.word)
            _walk_word_parts(p, src, atoms)
        elif p.kind == "redirect":
            write = _is_write(p) or write
            if not isinstance(p.output, int):
                _walk_word_parts(p.output, src, atoms)
        elif p.kind == "reservedword":            # e.g. `!`
            continue
        else:
            raise _Opaque(f"unsupported_{p.kind}")
    s, e = node.pos
    return Atom(" ".join(words), src[s:e], write_redirect=write)

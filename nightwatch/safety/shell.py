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
class Word:
    """One argv word: its value after quote removal, its source slice, and what bash would do to it."""
    text: str
    raw: str
    assignment: bool = False     # `VAR=value` prefix (changes the program's environment)
    expands: bool = False        # $VAR, ${..}, $(..), backticks or ~: the value is not what we read
    glob: bool = False           # unquoted * ? [ or brace expansion: bash rewrites the argument list


@dataclass(frozen=True)
class Atom:
    text: str                    # words joined by single spaces, quotes removed (bash semantics)
    raw: str                     # the source slice as written
    opaque: bool = False
    write_redirect: bool = False
    reason: str = ""             # why an atom is opaque
    words: tuple[Word, ...] = ()  # argv as bash would build it (empty for opaque/compound atoms)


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


_EXPANSION_PARTS = {"parameter", "commandsubstitution", "processsubstitution", "tilde"}


def _has_expansion(node) -> bool:
    for p in getattr(node, "parts", None) or []:
        if p.kind in _EXPANSION_PARTS or _has_expansion(p):
            return True
    return False


def _unquoted_glob(raw: str) -> bool:
    """True when bash would pathname- or brace-expand this word (glob chars outside quotes)."""
    quote = ""
    i = 0
    brace_open = False
    while i < len(raw):
        c = raw[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\":
            i += 1                                # escaped char is literal (also inside "")
        elif quote == '"':
            if c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
        elif c in "*?[":
            return True
        elif c == "{":
            brace_open = True
        elif brace_open and c in ",." and (c == "," or raw[i:i + 2] == ".."):
            return True
        i += 1
    return False


def _word(p, src: str) -> Word:
    s, e = p.pos
    raw = src[s:e]
    return Word(p.word, raw, assignment=p.kind == "assignment",
                expands=_has_expansion(p) or "`" in raw or "$" in _strip_single_quoted(raw),
                glob=_unquoted_glob(raw))


def _strip_single_quoted(raw: str) -> str:
    out, quote, i = [], "", 0
    while i < len(raw):
        c = raw[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\" and i + 1 < len(raw):
            i += 2
            continue
        else:
            if c == "'" and quote == "":
                quote = "'"
            elif c == '"':
                quote = "" if quote == '"' else '"'
            else:
                out.append(c)
        i += 1
    return "".join(out)


def _command_atom(node, src: str, atoms: list[Atom]) -> Atom:
    words: list[str] = []
    argv: list[Word] = []
    write = False
    for p in node.parts:
        if p.kind in ("word", "assignment"):
            words.append(p.word)
            argv.append(_word(p, src))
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
    return Atom(" ".join(words), src[s:e], write_redirect=write, words=tuple(argv))

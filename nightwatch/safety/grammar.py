"""Per-program argument grammars: the seeded allowlist, checked argument by argument.

A prefix regex such as `^sort\\b` vouches for the program name only, and every read-only
program has some flag that executes code, writes a file or talks to the network
(`rg --pre sh`, `sort --compress-program=sh`, `git log --output=f`, `kubectl --server=...`).
Instead of chasing those with deny regexes, each allowed program has a grammar
(`command_grammars.yaml`): known-safe flags only, typed option values and operands, explicit
subcommands. Anything not described is rejected.

Before any grammar, `word_problem` runs program-independent checks on every word of every
atom (org-allowlisted ones included): no `VAR=` prefixes, no `$`/backtick/`~` expansion (the
value we read is not the value that runs), no unquoted globs, no sensitive paths.
"""
from __future__ import annotations

import fnmatch
import functools
import ipaddress
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .shell import Word

_FILE = Path(__file__).with_name("command_grammars.yaml")
_PIECE_SPLIT = re.compile(r"[=:@,]")
_HOST_CHARS = re.compile(r"[a-z0-9.-]{1,253}")
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
_JQ_FORBIDDEN = re.compile(r"\benv\b|\$ENV\b|\$__prog|\bimport\b|\binclude\b|\bmodulemeta\b|\bget_search_list\b|\binput_filename\b")
_YQ_FORBIDDEN = re.compile(r"\benv\b|\bstrenv\b|\benvsubst\b|\bload(?:_\w+)?\b|\beval\b|\$ENV\b|\bfrom_file\b", re.I)


@dataclass(frozen=True)
class Grammars:
    programs: dict[str, dict[str, Any]]
    types: dict[str, Any]
    network: dict[str, Any]
    sensitive: tuple[tuple[bool, tuple[str, ...]], ...]    # (anchored, segment patterns)


@functools.lru_cache(maxsize=1)
def grammars() -> Grammars:
    data = yaml.safe_load(_FILE.read_text(encoding="utf-8")) or {}
    sensitive = []
    for p in data.get("sensitive_paths", []) or []:
        p = str(p).lower()
        sensitive.append((p.startswith("/"), tuple(s for s in p.split("/") if s)))
    return Grammars(programs=data.get("programs") or {}, types=data.get("types") or {},
                    network=data.get("network") or {}, sensitive=tuple(sensitive))


# --- program-independent word checks -----------------------------------------------------
def sensitive_path(value: str) -> bool:
    """True when `value` (a path, or a word holding one after = : @ ,) names a sensitive file."""
    g = grammars()
    for piece in {value, *_PIECE_SPLIT.split(value)}:
        if not piece:
            continue
        norm = posixpath.normpath(piece.lower())
        anchored = norm.startswith("/")
        segs = [s for s in norm.split("/") if s]
        for anchored_pat, pat in g.sensitive:
            if anchored_pat:
                if anchored and len(segs) >= len(pat) and _segs_match(segs[:len(pat)], pat):
                    return True
            else:
                for i in range(len(segs) - len(pat) + 1):
                    if _segs_match(segs[i:i + len(pat)], pat):
                        return True
    return False


def _segs_match(segs: list[str], pat: tuple[str, ...]) -> bool:
    return all(fnmatch.fnmatchcase(s, p) for s, p in zip(segs, pat))


def word_problem(w: Word) -> str | None:
    if w.assignment:
        return "env_assignment"
    if w.expands:
        return "expansion"
    if w.glob:
        return "glob"
    # Path-looking pieces of every word; bare names (`.env`) are checked where a path is expected.
    if "/" in w.text and sensitive_path(w.text):
        return "sensitive_path"
    return None


# --- hosts and URLs ----------------------------------------------------------------------
def host_problem(host: str, *, allowlist: bool) -> str | None:
    net = grammars().network
    host = (host or "").lower().rstrip(".")
    if not _HOST_CHARS.fullmatch(host):
        return "bad_host"
    if host in {str(h).lower() for h in net.get("deny_hosts", [])}:
        return "metadata_host"
    labels = host.split(".")
    if any(_NUMERIC_LABEL.fullmatch(lb) for lb in labels):
        # An IP literal. Only canonical dotted-decimal is accepted: hex/octal/integer forms are
        # how SSRF filters get bypassed (0xa9fea9fe == 169.254.169.254).
        if len(labels) != 4 or not all(lb.isdigit() and (lb == "0" or not lb.startswith("0")) for lb in labels):
            return "ip_notation"
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            return "ip_notation"
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip == ipaddress.IPv4Address("100.100.100.200"):
            return "metadata_host"
        if not allowlist:
            return None
        if net.get("allow_private_ipv4") and (ip.is_private or ip.is_loopback):
            return None
        return "host_not_allowlisted"
    if not allowlist:
        return None
    if host == "localhost" or (len(labels) == 1 and net.get("allow_single_label")):
        return None
    if any(host.endswith(str(s).lower()) for s in net.get("allow_host_suffixes", [])):
        return None
    return "host_not_allowlisted"


def url_problem(value: str) -> str | None:
    if any(c in value for c in "[]{}\\ \t") or not value:
        return "bad_url"                      # curl URL globbing, IPv6 literals, odd whitespace
    if "://" not in value:
        value = "http://" + value
    elif not re.match(r"(?i)https?://", value):
        return "bad_scheme"
    try:
        u = urlsplit(value)
        if u.username is not None or u.password is not None or "@" in u.netloc:
            return "url_userinfo"
        _ = u.port                            # raises on a malformed port
    except ValueError:
        return "bad_url"
    return host_problem(u.hostname or "", allowlist=True)


# --- grammar evaluation ------------------------------------------------------------------
class _Reject(Exception):
    pass


def check_program(words: tuple[Word, ...]) -> tuple[bool, str]:
    """(known, problem). known=False: no grammar for this program; problem '' = accepted."""
    prog = words[0].text
    spec = grammars().programs.get(prog)
    if spec is None or "/" in prog:
        return False, "not_allowlisted"
    try:
        _Parser(prog, spec, [w.text for w in words[1:]]).run()
    except _Reject as e:
        return True, str(e)
    return True, ""


class _Parser:
    def __init__(self, prog: str, spec: dict, args: list[str]):
        self.prog = prog
        self.chain = [spec]
        self.args = args
        self.seen: set[str] = set()
        self.operands: list[str] = []

    # union of the flags/options of the program and the chosen subcommands
    def _flags(self) -> set[str]:
        return {str(f) for s in self.chain for f in s.get("flags", []) or []}

    def _options(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for s in self.chain:
            out.update({str(k): v for k, v in (s.get("options") or {}).items()})
        return out

    def _arity(self, opt: str) -> int:
        for s in reversed(self.chain):
            a = (s.get("option_arity") or {}).get(opt)
            if a:
                return int(a)
        return 1

    def _any(self, key: str) -> bool:
        return any(s.get(key) for s in self.chain)

    def run(self) -> None:
        i, end_opts = 0, False
        while i < len(self.args):
            w = self.args[i]
            cur = self.chain[-1]
            if cur.get("raw_operands"):
                if not self.operands and w in (cur.get("forbidden") or []):
                    raise _Reject(f"flag_{w[:40]}")
                if w in self._flags() and not self.operands:
                    self.seen.add(w)
                else:
                    self.operands.append(w)
                i += 1
                continue
            if not end_opts and w == "--":
                end_opts = True
                i += 1
                continue
            if not end_opts and self._flag_like(w):
                i = self._flag(w, i)
                continue
            subs = cur.get("subcommands")
            if subs and not self.operands:
                sub = subs.get(w)
                if sub is None:
                    raise _Reject(f"subcommand_{w[:32]}")
                self.chain.append(sub)
                i += 1
                continue
            self.operands.append(w)
            i += 1
        self._finish()

    def _flag_like(self, w: str) -> bool:
        if w in self._flags() or w in self._options():
            return True
        if w.startswith("+") and self._any("plus_options"):
            return True
        return w.startswith("-") and len(w) > 1

    def _flag(self, w: str, i: int) -> int:
        flags, options = self._flags(), self._options()
        if w in flags:
            self.seen.add(w)
            return i + 1
        if w in options:
            return self._take(w, i + 1)
        if w.startswith("+") and self._any("plus_options"):
            if not re.fullmatch(r"\+[a-z0-9-]{1,32}(?:=[A-Za-z0-9._:-]{1,64})?", w):
                raise _Reject("bad_plus_option")
            return i + 1
        if self._any("numeric_flag") and re.fullmatch(r"-\d{1,9}", w):
            return i + 1
        if w.startswith("--"):
            name, eq, value = w.partition("=")
            if eq and name in options and self._arity(name) == 1:
                self.seen.add(name)
                self._value(name, options[name], value)
                return i + 1
            raise _Reject(f"flag_{name[:40]}")
        if self._any("single_dash_long"):
            raise _Reject(f"flag_{w[:40]}")
        # clustered short flags: -sS, -n5, -sSw '%{x}'
        for j in range(1, len(w)):
            f = "-" + w[j]
            if f in flags:
                self.seen.add(f)
                continue
            if f in options:
                rest = w[j + 1:]
                if rest:
                    self.seen.add(f)
                    self._value(f, options[f], rest[1:] if rest.startswith("=") else rest)
                    return i + 1
                return self._take(f, i + 1)
            raise _Reject(f"flag_{f}")
        return i + 1

    def _take(self, opt: str, i: int) -> int:
        n = self._arity(opt)
        if i + n > len(self.args):
            raise _Reject(f"missing_value_{opt}")
        self.seen.add(opt)
        typ = self._options()[opt]
        for k in range(n):
            # for multi-word options (jq --arg name value) every word is checked as text
            self._value(opt, typ if n == 1 else "text", self.args[i + k])
        return i + n

    def _value(self, opt: str, typ: Any, value: str) -> None:
        problem = value_problem(typ, value)
        if problem:
            raise _Reject(f"value_{opt}_{problem}")

    def _finish(self) -> None:
        spec = self.chain[-1]
        if spec.get("subcommands"):
            raise _Reject("missing_subcommand")
        req = [str(r) for s in self.chain for r in s.get("requires_any", []) or []]
        if req and not any(r in self.seen for r in req):
            raise _Reject(f"requires_{req[0]}")
        if spec.get("raw_operands"):
            return
        ops = self.operands
        typ = spec.get("operands", "none")
        if typ == "none":
            if ops:
                raise _Reject("unexpected_operand")
            return
        mx = spec.get("max_operands")
        if mx is not None and len(ops) > int(mx):
            raise _Reject("too_many_operands")
        types = list(typ) if isinstance(typ, list) else [typ]      # positional types; a nested list is an enum
        if spec.get("pattern_first") and not ({"-e", "--regexp"} & self.seen) and ops:
            types = ["text", *types]
        for k, v in enumerate(ops):
            t = types[min(k, len(types) - 1)]
            problem = value_problem(t, v)
            if problem:
                raise _Reject(f"operand_{problem}")


def value_problem(typ: Any, value: str) -> str | None:
    if isinstance(typ, list):
        return None if value in [str(x) for x in typ] else "not_in_enum"
    typ = str(typ)
    named = grammars().types.get(typ)
    if named is not None:
        return value_problem(named, value)
    if typ.startswith("re:"):
        return None if re.fullmatch(typ[3:], value) else "bad_format"
    if typ == "text":
        return None
    if typ == "int":
        return None if re.fullmatch(r"\d{1,12}", value) else "not_int"
    if typ == "path":
        return "sensitive_path" if (not value or sensitive_path(value)) else None
    if typ == "url":
        return url_problem(value)
    if typ == "host":
        return host_problem(value.lstrip("@"), allowlist=False)
    if typ == "hostport":
        host, _, port = value.rpartition(":")
        if not port.isdigit():
            return "bad_port"
        return host_problem(host, allowlist=False)
    if typ == "no_at":
        return "reads_file" if value.startswith("@") or "%output" in value.lower() else None
    if typ == "k8s_resource":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/,-]{0,252}", value):
            return "bad_format"
        if re.search(r"(?:^|[,/])secrets?(?:$|[,/.])", value, re.I):
            return "secret_resource"
        return None
    if typ == "jq_filter":
        return "jq_forbidden" if _JQ_FORBIDDEN.search(value) else None
    if typ == "yq_filter":
        return "yq_forbidden" if _YQ_FORBIDDEN.search(value) else None
    return f"unknown_type_{typ}"          # a grammar typo fails closed

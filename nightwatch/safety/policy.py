"""Org policy layer, over EVERY atomic command: deny rules, then word checks, then grammars.

Per atom: seeded and org deny rules (any hit blocks); opaque constructs and write redirects
block; every word must pass `grammar.word_problem` (no expansion, glob, VAR= prefix or
sensitive path); then the program must be accepted by its argument grammar
(`command_grammars.yaml`: known-safe flags, typed operands). An allow rule (seed
`policy_seed.yaml` or the org's rows in `policy_rules`) can admit an atom no grammar accepts. Org regexes are user input, so they are compiled with the `regex` library
(per-match timeouts) and screened for catastrophic-backtracking shapes such as `(a+)+`:
* a risky or invalid ALLOW rule is dropped (dropping an allow can only deny more);
* a risky DENY rule is kept, and a match that times out counts as a hit;
* an invalid (uncompilable) DENY rule makes the whole policy refuse everything, because
  silently skipping a deny the org wrote would let through what it meant to stop.
A failure to read `policy_rules` raises; the pipeline turns that into a block (FAIL CLOSED).
"""
from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import regex
import yaml

from ..db import Database
from .grammar import check_program, word_problem
from .shell import split_command
from .verdict import LAYER_POLICY, Verdict

log = logging.getLogger("nightwatch.safety.policy")

_SEED_FILE = Path(__file__).with_name("policy_seed.yaml")
# Per-evaluation budget for one regex on one atom. Seeds and sane org rules take microseconds;
# this only bounds a pathological pattern. An algorithmic constant, not an operational limit.
MATCH_TIMEOUT_S = 0.05
# A quantified group that itself contains a quantifier: (a+)+  (\w*)*  (x|y+){2,}
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d+,?\d*\})(?:[^()\\]|\\.)*\)(?:[+*]|\{\d+,\d*\})")
# Back-references can make matching exponential regardless of shape.
_BACKREF = re.compile(r"\\[1-9]|\(\?P=")


def backtracking_risk(pattern: str) -> bool:
    return bool(_NESTED_QUANTIFIER.search(pattern) or _BACKREF.search(pattern))


@dataclass(frozen=True)
class PolicyRule:
    id: str
    kind: str          # allow | deny
    rx: "regex.Pattern[str]"
    source: str        # seed | org


@dataclass
class PolicySet:
    deny: list[PolicyRule] = field(default_factory=list)
    allow: list[PolicyRule] = field(default_factory=list)
    broken_rule: str | None = None     # id of an uncompilable org deny rule

    def evaluate(self, command: str) -> Verdict:
        if self.broken_rule is not None:
            return Verdict.block(LAYER_POLICY, f"policy.invalid_deny_rule.{self.broken_rule}",
                                 "an org deny rule cannot be compiled; refusing everything until it is fixed")
        atoms = split_command(command)
        if not atoms:
            return Verdict.block(LAYER_POLICY, "policy.empty_command", "no command to evaluate")
        for atom in atoms:
            for rule in self.deny:
                if _deny_hit(rule, atom.text) or _deny_hit(rule, atom.raw):
                    return Verdict.block(LAYER_POLICY, f"policy.deny.{rule.id}", f"denied by rule {rule.id}")
            if atom.opaque:
                # Heredocs, process substitution, unparseable text: the commands that would
                # really run are not visible, so no allow rule can vouch for them.
                return Verdict.block(LAYER_POLICY, f"policy.opaque.{atom.reason}",
                                     "construct cannot be evaluated command by command")
            if atom.write_redirect:
                return Verdict.block(LAYER_POLICY, "policy.write_redirect", "output redirection writes a file")
            if not atom.words:
                return Verdict.block(LAYER_POLICY, "policy.opaque.no_words", "no argv to evaluate")
            for w in atom.words:
                problem = word_problem(w)
                if problem:
                    return Verdict.block(LAYER_POLICY, f"policy.args.{problem}",
                                         f"argument {w.raw[:60]!r} is not allowed ({problem})")
            prog = atom.words[0].text
            known, problem = check_program(atom.words)
            if not problem:
                continue
            # The seeded grammar refused (or does not know) this program: only an explicit allow
            # rule (seed or org) can still vouch for the atom.
            if any(_allow_hit(rule, atom.text) for rule in self.allow):
                continue
            if not known:
                return Verdict.block(LAYER_POLICY, "policy.not_allowlisted",
                                     f"command {prog!r} is not on the allowlist")
            return Verdict.block(LAYER_POLICY, f"policy.args.{prog[:24]}",
                                 f"{prog} arguments outside its read-only grammar ({problem})")
        return Verdict.allow(LAYER_POLICY)


def _deny_hit(rule: PolicyRule, text: str) -> bool:
    try:
        return rule.rx.search(text, timeout=MATCH_TIMEOUT_S) is not None
    except TimeoutError:
        return True        # cannot prove the deny rule misses -> treat as a hit (fail closed)


def _allow_hit(rule: PolicyRule, text: str) -> bool:
    try:
        return rule.rx.search(text, timeout=MATCH_TIMEOUT_S) is not None
    except TimeoutError:
        return False       # cannot prove the allow rule matches -> not allowed (fail closed)


@functools.lru_cache(maxsize=1)
def _seed_rules() -> tuple[list[PolicyRule], list[PolicyRule]]:
    data = yaml.safe_load(_SEED_FILE.read_text(encoding="utf-8")) or {}
    allow = [PolicyRule(r["id"], "allow", regex.compile(r["pattern"]), "seed") for r in data.get("allow", [])]
    deny = [PolicyRule(r["id"], "deny", regex.compile(r["pattern"]), "seed") for r in data.get("deny", [])]
    return allow, deny


def build_policy(rows: list[dict]) -> PolicySet:
    allow, deny = _seed_rules()
    ps = PolicySet(deny=list(deny), allow=list(allow))
    for row in rows:
        kind = str(row.get("kind", "")).lower()
        rid = f"org{row.get('id')}"
        pattern = str(row.get("pattern") or "")
        if kind not in ("allow", "deny") or not pattern:
            log.warning("policy rule %s ignored: bad kind or empty pattern", rid)
            continue
        risky = backtracking_risk(pattern)
        try:
            rx = regex.compile(pattern)
        except regex.error:
            if kind == "deny":
                ps.broken_rule = rid
            log.warning("policy %s rule %s does not compile", kind, rid)
            continue
        if kind == "allow":
            if risky:
                log.warning("policy allow rule %s dropped: catastrophic-backtracking risk", rid)
                continue
            ps.allow.append(PolicyRule(rid, "allow", rx, "org"))
        else:
            if risky:
                log.warning("policy deny rule %s kept under a match timeout: backtracking risk", rid)
            ps.deny.append(PolicyRule(rid, "deny", rx, "org"))
    return ps


class PolicyStore:
    """Reads org rules on every evaluation (rules may change at any time; no stale cache)."""

    def __init__(self, db: Database | None):
        self.db = db

    async def load(self, org: str) -> PolicySet:
        rows: list[dict] = []
        if self.db is not None:
            # No try/except here on purpose: a fetch error must surface so the caller blocks.
            recs = await self.db.fetch(
                "SELECT id, kind, pattern FROM policy_rules WHERE org=$1 AND enabled ORDER BY id", org)
            rows = [dict(r) for r in recs]
        return build_policy(rows)

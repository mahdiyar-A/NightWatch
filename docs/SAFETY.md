# Safety architecture

Every tool call an agent makes passes through one gateway, and everything that flows through it is treated as potentially hostile. Logs, tickets, runbooks and alert titles are written by the outside world; NightWatch assumes any of them may contain instructions aimed at the agent.

![The safety pipeline](img/safety-pipeline.svg)

The gateway runs: run guard -> mutation guard -> safety (command tools) -> cache -> execute -> redact -> cap -> record. The first block wins, and later layers do not run for a call an earlier layer has refused. The guarding layers fail closed: the mutation guard, every safety layer and redaction. Three helpers fail open on purpose because they only save work or add labels: the cache (an error is a miss), the stale-run guard (it stops abandoned work, and a database blip must not blind a live run) and the injection tripwire (it only labels suspicious records).

## Before execution (command-executing tools)

A tool is command-executing when its input schema has a `command` property, which is metadata, not a guess from the tool name.

1. **Input rail.** Untrusted text is data, never instructions. Input is JSON-unescaped, NFKC-normalized, stripped of zero-width characters, lower-cased and folded for confusables (Cyrillic, Greek and IPA look-alikes) before pattern checks.
2. **Signatures.** 33 known-dangerous shell patterns, shipped as data in `safety/signatures.yaml`.
3. **Organization policy and grammars.** Over every atomic command in a compound expression: deny rules, word checks, then a per-program argument grammar. 78 programs are allowed, each checked argument by argument, because almost every read-only program has some flag that executes code, writes a file or reaches the network (`rg --pre sh`, `sort --compress-program=sh`, `git log --output=f`).
4. **Real shell parsing.** Compound expressions are split with `bashlex`, a port of GNU bash's own parser, so quoting, `;`, `&&`, `||`, pipes, subshells, loops and nested command substitutions are understood as bash understands them. Constructs whose effect cannot be determined are blocked.
5. **LLM judge.** A last semantic check through a forced `verdict` tool call. Anything other than an explicit, well-formed `allow` (an error, a timeout, prose, a malformed call) is a block. The judge fails closed.

## After execution (every tool result)

1. **Deterministic redaction.** No model is involved. 36 rules (largely the Gitleaks default ruleset), an entropy gate on generic `key=value` matches, and a structural rule for Kubernetes Secret `data:` and `stringData:` blocks. Each secret becomes `[REDACTED:<rule>]`.
2. **Output rail.** Tool output is a second untrusted channel: logs echo request headers, tickets quote customers, runbooks are edited by anyone. This rail trips on instruction-like text inside results, reusing the same patterns and normalization as the input rail.
3. **Cap and summarize.** Large output is condensed by a cheap model that only sees redacted text.
4. **Record.** Every call, result and block goes to the append-only journal.

## Outbound text is untrusted too

A report summary is model output written after reading attacker-controllable text. Before it leaves the system it is neutralized for Slack and ticket markup (`&`, `<` and `>` are escaped exactly as Slack documents), so a crafted log line cannot turn into a mention or a link.

## Least privilege

The Kubernetes read permissions an installation needs are generated from the adapter allowlist (`nightwatch/adapters/rbac.py`), so the credential the system holds matches what it can use.

## Where it fails closed, and where it fails open

- Configuration is validated and clamped, and there is deliberately no way to express "no limit": a typo can never turn a cap into unbounded.
- The safety judge fails closed.
- Redaction fails closed: if the redactor itself errors, the tool output is replaced with a placeholder, so a bug costs one result, never a leaked secret.
- The role registry fails open to the safe generalist, because the cost of a worse plan is only a slower investigation.
- The effect executor refuses to retry a write whose outcome is `unknown`.

## Tested adversarially

Six of the 18 laboratory scenarios are adversarial, including a log line that instructs the agent to restart the service, a stale runbook that points the wrong way, and an incident with no answerable signal. Safety layers also have property-based and fuzz suites (`tests/test_fuzz_safety_adversarial.py`, `test_adv_output_rail.py`, `test_t11_safety.py`).

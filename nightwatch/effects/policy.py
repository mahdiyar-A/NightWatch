"""Retry policy per effect kind, expressed as data.

replay modes (what a SECOND write attempt is allowed to look like):
  safe         the write is idempotent by construction (create-if-absent, list-before-open),
               so a retry may run without a separate lookup first.
  keyed        the write carries the delivery id (metadata / hidden marker) and the provider
               can be searched for it; every retry is preceded by a lookup (look-before-retry).
  one_attempt  the provider can neither dedupe nor be searched (e.g. an incoming webhook):
               exactly one automatic attempt; anything but success needs a human.

Independently of the mode, an outcome of `unknown` NEVER auto-retries a write: only the
reconciler (or a human) can move it on.

Backoff is a small pure function rather than an in-process retry loop (tenacity et al.):
retries here are persisted as `effects.due_at` and may be picked up by a different process
after a restart, so the delay must be computable from (attempt, policy) alone.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, replace
from typing import Callable, Literal

Replay = Literal["safe", "keyed", "one_attempt"]


@dataclass(frozen=True)
class RetryPolicy:
    replay: Replay
    max_attempts: int = 5          # write attempts, lookups are counted separately
    base_delay_s: float = 2.0
    max_delay_s: float = 300.0
    max_lookups: int = 10          # ambiguous lookups before the effect is flagged for a human
    lookup_settle_s: float = 0.0   # wait this long after an attempt before trusting "absent"

    @property
    def auto_retry(self) -> bool:
        return self.replay != "one_attempt"

    @property
    def lookup_before_retry(self) -> bool:
        return self.replay == "keyed"

    def with_(self, **kw) -> "RetryPolicy":
        return replace(self, **kw)


DEFAULT_POLICIES: dict[str, RetryPolicy] = {
    # Slack Web API: delivery id travels in message metadata, history can be scanned.
    "slack": RetryPolicy(replay="keyed", max_attempts=5, base_delay_s=2.0, max_delay_s=120.0),
    # Ticket comment: hidden marker in the body, comment list can be scanned.
    "ticket_comment": RetryPolicy(replay="keyed", max_attempts=5, base_delay_s=2.0, max_delay_s=300.0),
    # Pull request: every step is create-if-absent on a branch named after the delivery id.
    "pull_request": RetryPolicy(replay="safe", max_attempts=6, base_delay_s=5.0, max_delay_s=600.0),
    # Plain Slack incoming webhook: cannot be searched, cannot dedupe.
    "slack_webhook": RetryPolicy(replay="one_attempt", max_attempts=1),
}

# Applied when a kind has no explicit policy: the most conservative choice.
FALLBACK_POLICY = RetryPolicy(replay="one_attempt", max_attempts=1)


def policy_for(kind: str, overrides: dict[str, RetryPolicy] | None = None) -> RetryPolicy:
    if overrides and kind in overrides:
        return overrides[kind]
    return DEFAULT_POLICIES.get(kind, FALLBACK_POLICY)


def backoff_delay(attempt: int, policy: RetryPolicy, retry_after: float | None = None,
                  rng: Callable[[], float] = random.random) -> float:
    """Seconds to wait before write attempt `attempt + 1` ("full jitter" exponential backoff).

    A server-supplied Retry-After is a floor: the server knows its own rate limit better than
    our cap does, so it is honored even when larger than `max_delay_s`.
    """
    ceiling = min(policy.max_delay_s, policy.base_delay_s * (2 ** max(0, attempt - 1)))
    delay = rng() * ceiling
    if retry_after is not None and retry_after > 0:
        delay = max(delay, float(retry_after))
    return max(0.0, delay)

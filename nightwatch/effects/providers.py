"""EffectProvider protocol and the per-kind adapters (Slack message, ticket comment, pull request).

Every effect is a small state machine of named steps. A provider exposes:
    steps                    ordered step names (single-step effects have one)
    apply(step, eff, body)   perform the write for one step -> Receipt, or raise a ProviderError
    probe(step, eff, body)   read-only: did this step land?  -> Probe(found|absent|ambiguous)

`probe` is the reconciler's per-kind query and must only answer `absent` when the search was
COMPLETE (every page read). A partial scan is `ambiguous`: "we did not see it" is not proof.

The delivery id is embedded in every write so it can be found later:
    Slack          message metadata  {event_type: nightwatch_effect, event_payload: {delivery_id}}
    ticket comment hidden HTML comment marker in the body
    pull request   branch name derived from the delivery id (no timestamps), marker in PR body

The adapters talk to small service-client protocols (SlackAPI, IssueAPI, RepoAPI). The fakes
in `fakes.py` and the httpx clients in `clients.py` both implement them, so the step logic
exercised by the crash-injection tests is exactly the logic used against real services.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .ledger import EffectRow

# ---------------------------------------------------------------- errors


class ProviderError(Exception):
    """Base class. Subclasses say what we KNOW about whether the write landed."""

    def __init__(self, message: str, *, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class NotDelivered(ProviderError):
    """Provably did not take effect (connection refused before sending, 429, 400-class validation
    that the provider guarantees is atomic). A retry is allowed by policy."""


class RateLimited(NotDelivered):
    """429: not processed; honor Retry-After."""


class Ambiguous(ProviderError):
    """May or may not have landed: timeout after sending, lost response, 5xx, connection reset."""


class Permanent(ProviderError):
    """Will never succeed as-is (auth, not found, forbidden, conflicting foreign state). No retries."""


class AlreadyExists(ProviderError):
    """Create-if-absent hit an existing object; the adapter decides whether it is ours."""


# ---------------------------------------------------------------- results


@dataclass
class Receipt:
    evidence: dict[str, Any] = field(default_factory=dict)
    confirmed: bool = True     # False: provider acked without a checkable reference -> outcome `accepted`


@dataclass
class Probe:
    state: Literal["found", "absent", "ambiguous"]
    evidence: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def found(cls, **ev: Any) -> "Probe":
        return cls("found", ev)

    @classmethod
    def absent(cls, **ev: Any) -> "Probe":
        return cls("absent", ev)

    @classmethod
    def ambiguous(cls, **ev: Any) -> "Probe":
        return cls("ambiguous", ev)


class EffectProvider(Protocol):
    kind: str
    steps: tuple[str, ...]

    async def apply(self, step: str, effect: EffectRow, payload: dict[str, Any]) -> Receipt: ...

    async def probe(self, step: str, effect: EffectRow, payload: dict[str, Any]) -> Probe: ...


# ---------------------------------------------------------------- service clients


class SlackAPI(Protocol):
    async def post_message(self, channel: str, text: str, metadata: dict[str, Any], blocks: list[dict[str, Any]] | None = None) -> dict[str, Any]: ...

    async def history(self, channel: str, oldest: float | None) -> tuple[list[dict[str, Any]], bool]:
        """(messages, complete). complete=False if the scan stopped early (page cap)."""
        ...


class IssueAPI(Protocol):
    async def create_comment(self, repo: str, issue: int | str, body: str) -> dict[str, Any]: ...

    async def list_comments(self, repo: str, issue: int | str) -> tuple[list[dict[str, Any]], bool]: ...


class RepoAPI(Protocol):
    async def ref_sha(self, repo: str, ref: str) -> str: ...

    async def branch_head(self, repo: str, branch: str) -> str | None: ...

    async def create_branch(self, repo: str, branch: str, sha: str) -> dict[str, Any]: ...  # AlreadyExists

    async def get_file(self, repo: str, path: str, ref: str) -> tuple[str, str] | None: ...  # (content, blob sha)

    async def put_file(self, repo: str, path: str, content: str, message: str, branch: str,
                       blob_sha: str | None) -> dict[str, Any]: ...

    async def list_pulls(self, repo: str, head_branch: str) -> list[dict[str, Any]]: ...  # all states

    async def create_pull(self, repo: str, head: str, base: str, title: str, body: str) -> dict[str, Any]: ...


# ---------------------------------------------------------------- id embedding

SLACK_EVENT_TYPE = "nightwatch_effect"


def ticket_marker(did: str) -> str:
    return f"<!-- nightwatch-delivery:{did} -->"


def branch_name(did: str) -> str:
    """Deterministic: derived only from the delivery id, never from a clock."""
    return f"nightwatch/effect-{did}"


def _step_error(step: str, steps: tuple[str, ...]) -> None:
    if step not in steps:
        raise Permanent(f"unknown step {step!r}")


# ---------------------------------------------------------------- adapters


class SlackEffects:
    """Payload: {channel, text}. Target (stable): e.g. {channel, purpose}."""
    kind = "slack"
    steps = ("post",)

    def __init__(self, api: SlackAPI, lookback_s: float = 600.0):
        self.api = api
        self.lookback_s = lookback_s

    async def apply(self, step, effect, payload):
        _step_error(step, self.steps)
        meta = {"event_type": SLACK_EVENT_TYPE, "event_payload": {"delivery_id": effect.delivery_id}}
        kwargs = {"blocks": payload["blocks"]} if payload.get("blocks") is not None else {}
        res = await self.api.post_message(payload["channel"], payload["text"], meta, **kwargs)
        ts = res.get("ts")
        return Receipt({"channel": payload["channel"], "ts": ts}, confirmed=ts is not None)

    async def probe(self, step, effect, payload):
        _step_error(step, self.steps)
        oldest = effect.created_at.timestamp() - self.lookback_s if effect.created_at else None
        messages, complete = await self.api.history(payload["channel"], oldest)
        for m in messages:
            md = (m.get("metadata") or {})
            if md.get("event_type") == SLACK_EVENT_TYPE and \
                    (md.get("event_payload") or {}).get("delivery_id") == effect.delivery_id:
                return Probe.found(channel=payload["channel"], ts=m.get("ts"))
        return Probe.absent(scanned=len(messages)) if complete else Probe.ambiguous(reason="history scan incomplete")


class TicketCommentEffects:
    """Payload: {repo, issue, body}. The marker is appended so the comment can be found later."""
    kind = "ticket_comment"
    steps = ("comment",)

    def __init__(self, api: IssueAPI):
        self.api = api

    async def apply(self, step, effect, payload):
        _step_error(step, self.steps)
        body = f"{payload['body']}\n\n{ticket_marker(effect.delivery_id)}"
        res = await self.api.create_comment(payload["repo"], payload["issue"], body)
        return Receipt({"comment_id": res.get("id"), "url": res.get("html_url")}, confirmed=res.get("id") is not None)

    async def probe(self, step, effect, payload):
        _step_error(step, self.steps)
        comments, complete = await self.api.list_comments(payload["repo"], payload["issue"])
        marker = ticket_marker(effect.delivery_id)
        hits = [c for c in comments if marker in (c.get("body") or "")]
        if hits:
            return Probe.found(comment_id=hits[0].get("id"), url=hits[0].get("html_url"), copies=len(hits))
        return Probe.absent(scanned=len(comments)) if complete else Probe.ambiguous(reason="comment scan incomplete")


class PullRequestEffects:
    """Payload: {repo, base, title, body, files: {path: content}}.

    Steps (each create-if-absent, resumed from `effects.step`):
      branch   create `nightwatch/effect-<delivery id>` at the base head; "already exists" with a
               head we recognise (base head, or our content already committed) is success.
      commit   write each file whose content differs; identical content is a no-op.
      open_pr  list PRs for the head branch FIRST (any state: a human closing ours is an answer,
               not an invitation to open another); create only if none.
    Never approves, never merges: the client has no such calls and refuses those endpoints.
    """
    kind = "pull_request"
    steps = ("branch", "commit", "open_pr")

    def __init__(self, api: RepoAPI):
        self.api = api

    @staticmethod
    def _commit_message(did: str) -> str:
        return f"NightWatch proposed change\n\nnightwatch-delivery: {did}"

    async def _content_matches(self, payload, branch: str) -> bool:
        for path, content in (payload.get("files") or {}).items():
            cur = await self.api.get_file(payload["repo"], path, branch)
            if cur is None or cur[0] != content:
                return False
        return True

    async def apply(self, step, effect, payload):
        _step_error(step, self.steps)
        repo, branch = payload["repo"], branch_name(effect.delivery_id)
        if step == "branch":
            base_sha = await self.api.ref_sha(repo, payload["base"])
            try:
                await self.api.create_branch(repo, branch, base_sha)
                return Receipt({"branch": branch, "head": base_sha})
            except AlreadyExists:
                head = await self.api.branch_head(repo, branch)
                if head == base_sha or (head and await self._content_matches(payload, branch)):
                    return Receipt({"branch": branch, "head": head, "already_existed": True})
                # The name embeds our delivery id, yet the head is foreign: stop, a human decides.
                raise Permanent(f"branch {branch} exists with unrecognised head {head}")
        if step == "commit":
            commits = []
            for path, content in (payload.get("files") or {}).items():
                cur = await self.api.get_file(repo, path, branch)
                if cur is not None and cur[0] == content:
                    continue
                res = await self.api.put_file(repo, path, content, self._commit_message(effect.delivery_id),
                                              branch, cur[1] if cur else None)
                commits.append(res.get("sha"))
            return Receipt({"branch": branch, "commits": commits})
        # open_pr: list first
        existing = await self.api.list_pulls(repo, branch)
        if existing:
            pr = existing[0]
            return Receipt({"number": pr.get("number"), "url": pr.get("html_url"), "state": pr.get("state"),
                            "already_existed": True})
        body = f"{payload.get('body', '')}\n\n{ticket_marker(effect.delivery_id)}"
        pr = await self.api.create_pull(repo, branch, payload["base"], payload["title"], body)
        return Receipt({"number": pr.get("number"), "url": pr.get("html_url"), "state": pr.get("state", "open")})

    async def probe(self, step, effect, payload):
        _step_error(step, self.steps)
        repo, branch = payload["repo"], branch_name(effect.delivery_id)
        if step == "branch":
            head = await self.api.branch_head(repo, branch)
            return Probe.found(branch=branch, head=head) if head else Probe.absent(branch=branch)
        if step == "commit":
            if await self.api.branch_head(repo, branch) is None:
                return Probe.absent(reason="branch missing")
            return Probe.found(branch=branch) if await self._content_matches(payload, branch) \
                else Probe.absent(branch=branch)
        prs = await self.api.list_pulls(repo, branch)
        if prs:
            return Probe.found(number=prs[0].get("number"), url=prs[0].get("html_url"), state=prs[0].get("state"))
        return Probe.absent(head=branch)

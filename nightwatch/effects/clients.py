"""Thin real clients (httpx) for Slack and GitHub implementing the service protocols in providers.py.

NOT exercised against live services: covered only by tests with `httpx.MockTransport`. They exist
so the adapters run unchanged in production; everything stateful lives in the executor.

Error mapping (the part that matters for exactly-once):
  connect error / connect timeout    -> NotDelivered   (no request bytes left this host)
  429                                -> RateLimited    (not processed; Retry-After honored)
  other 4xx                          -> Permanent      (422 "already exists" -> AlreadyExists)
  5xx, read/write timeout, reset     -> Ambiguous      (may have landed: reconcile, never resend)
"""
from __future__ import annotations

import base64
import re
from typing import Any

import httpx

from .providers import AlreadyExists, Ambiguous, NotDelivered, Permanent, RateLimited

MAX_PAGES = 10   # scans stop here and report "incomplete" (=> ambiguous, never "absent")


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return float(resp.headers.get("Retry-After", ""))
    except ValueError:
        return None


async def _send(client: httpx.AsyncClient, method: str, url: str, **kw: Any) -> httpx.Response:
    try:
        resp = await client.request(method, url, **kw)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise NotDelivered(f"connect failed: {type(e).__name__}") from e
    except httpx.TransportError as e:   # read/write timeouts, resets, protocol errors after sending
        raise Ambiguous(f"transport error after send: {type(e).__name__}") from e
    if resp.status_code == 429:
        raise RateLimited("rate limited", status=429, retry_after=_retry_after(resp))
    if resp.status_code >= 500:
        raise Ambiguous(f"server error {resp.status_code}", status=resp.status_code)
    return resp


class SlackWebClient:
    """Slack Web API (chat.postMessage with metadata, conversations.history for lookup)."""

    def __init__(self, token: str, base_url: str = "https://slack.com/api", client: httpx.AsyncClient | None = None,
                 timeout_s: float = 10.0):
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout_s)
        self._headers = {"Authorization": f"Bearer {token}"}

    async def post_message(self, channel: str, text: str, metadata: dict[str, Any], blocks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        resp = await _send(self._client, "POST", "/chat.postMessage", headers=self._headers,
                           json={"channel": channel, "text": text, "metadata": metadata, **({"blocks": blocks} if blocks is not None else {})})
        data = resp.json()
        if not data.get("ok"):
            # Slack validates before posting: an ok=false body means nothing was posted.
            if data.get("error") == "ratelimited":
                raise RateLimited("ratelimited", retry_after=_retry_after(resp))
            # Slack documents these as possibly partially applied: the message may exist, so reconcile, never assume.
            if data.get("error") in ("internal_error", "fatal_error", "request_timeout", "service_unavailable"):
                raise Ambiguous(f"slack error {data.get('error')}", status=resp.status_code)
            raise Permanent(f"slack error {data.get('error')}", status=resp.status_code)
        return {"ts": data.get("ts"), "channel": data.get("channel")}

    async def history(self, channel: str, oldest: float | None) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        cursor = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"channel": channel, "include_all_metadata": "true", "limit": 200}
            if oldest is not None:
                params["oldest"] = f"{oldest:.6f}"
            if cursor:
                params["cursor"] = cursor
            data = (await _send(self._client, "GET", "/conversations.history", headers=self._headers,
                                params=params)).json()
            if not data.get("ok"):
                raise Ambiguous(f"history failed: {data.get('error')}")
            out.extend(data.get("messages", []))
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not data.get("has_more") or not cursor:
                return out, True
        return out, False


class SlackWebhookClient:
    """Incoming webhook: write-only, cannot be searched. Use with the `one_attempt` policy
    (DEFAULT_POLICIES['slack_webhook']); lookups always come back incomplete -> ambiguous."""

    def __init__(self, url: str, client: httpx.AsyncClient | None = None, timeout_s: float = 10.0):
        self.url = url
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def post_message(self, channel: str, text: str, metadata: dict[str, Any], blocks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        resp = await _send(self._client, "POST", self.url, json={"text": text, **({"blocks": blocks} if blocks is not None else {})})
        if resp.status_code >= 400:
            raise Permanent(f"webhook {resp.status_code}", status=resp.status_code)
        return {}   # no ts: the executor records `accepted`, not `succeeded`

    async def history(self, channel: str, oldest: float | None) -> tuple[list[dict[str, Any]], bool]:
        return [], False


# Endpoints this product must never call: NightWatch comments and proposes, a human approves/merges.
_FORBIDDEN = (re.compile(r"/pulls/\d+/merge$"), re.compile(r"/pulls/\d+/reviews"), re.compile(r"/merges$"))


class GitHubClient:
    """GitHub REST client: issue comments (ticket kind) and branch/commit/PR (pull_request kind)."""

    def __init__(self, token: str, base_url: str = "https://api.github.com", client: httpx.AsyncClient | None = None,
                 timeout_s: float = 15.0):
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout_s)
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"}

    async def _req(self, method: str, path: str, ok404: bool = False, **kw: Any) -> httpx.Response | None:
        if any(p.search(path) for p in _FORBIDDEN):
            raise Permanent(f"refused: {path} would approve or merge")
        resp = await _send(self._client, method, path, headers=self._headers, **kw)
        if resp.status_code == 404 and ok404:
            return None
        if resp.status_code == 422 and "already exists" in resp.text.lower():
            raise AlreadyExists(resp.text[:200], status=422)
        if resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") == "0":
            raise RateLimited("secondary rate limit", status=403, retry_after=_retry_after(resp))
        if resp.status_code >= 400:
            raise Permanent(f"github {resp.status_code}: {resp.text[:200]}", status=resp.status_code)
        return resp

    async def _paged(self, path: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            resp = await self._req("GET", path, params={**params, "per_page": 100, "page": page})
            items = resp.json()
            out.extend(items)
            if len(items) < 100:
                return out, True
        return out, False

    # --- IssueAPI ---
    async def create_comment(self, repo: str, issue: int | str, body: str) -> dict[str, Any]:
        return (await self._req("POST", f"/repos/{repo}/issues/{issue}/comments", json={"body": body})).json()

    async def list_comments(self, repo: str, issue: int | str) -> tuple[list[dict[str, Any]], bool]:
        # Listing (not the search API): search is eventually consistent and could report a false "absent".
        return await self._paged(f"/repos/{repo}/issues/{issue}/comments", {})

    # --- RepoAPI ---
    async def ref_sha(self, repo: str, ref: str) -> str:
        return (await self._req("GET", f"/repos/{repo}/git/ref/heads/{ref}")).json()["object"]["sha"]

    async def branch_head(self, repo: str, branch: str) -> str | None:
        resp = await self._req("GET", f"/repos/{repo}/git/ref/heads/{branch}", ok404=True)
        return resp.json()["object"]["sha"] if resp is not None else None

    async def create_branch(self, repo: str, branch: str, sha: str) -> dict[str, Any]:
        return (await self._req("POST", f"/repos/{repo}/git/refs",
                                json={"ref": f"refs/heads/{branch}", "sha": sha})).json()

    async def get_file(self, repo: str, path: str, ref: str) -> tuple[str, str] | None:
        resp = await self._req("GET", f"/repos/{repo}/contents/{path}", ok404=True, params={"ref": ref})
        if resp is None:
            return None
        data = resp.json()
        return base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace"), data.get("sha")

    async def put_file(self, repo: str, path: str, content: str, message: str, branch: str,
                       blob_sha: str | None) -> dict[str, Any]:
        body = {"message": message, "branch": branch, "content": base64.b64encode(content.encode()).decode()}
        if blob_sha:
            body["sha"] = blob_sha
        data = (await self._req("PUT", f"/repos/{repo}/contents/{path}", json=body)).json()
        return {"sha": (data.get("commit") or {}).get("sha")}

    async def list_pulls(self, repo: str, head_branch: str) -> list[dict[str, Any]]:
        owner = repo.split("/")[0]
        items, _ = await self._paged(f"/repos/{repo}/pulls", {"head": f"{owner}:{head_branch}", "state": "all"})
        return items

    async def create_pull(self, repo: str, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        return (await self._req("POST", f"/repos/{repo}/pulls",
                                json={"title": title, "head": head, "base": base, "body": body})).json()

    async def aclose(self) -> None:
        await self._client.aclose()

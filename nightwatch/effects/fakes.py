"""In-memory fake services for Slack, a ticket tracker and a code host, with fault injection.

The fakes NEVER dedupe: like the real services, calling a write twice lands it twice. That is
exactly what the executor must prevent. Three modes (applied to the first `times` calls of the
write operations named in `ops`):

  DROP_RESPONSE        commit the write, then raise `Ambiguous` (response lost, effect landed)
  FAIL_BEFORE_COMMIT   raise `Ambiguous` without committing (response lost, effect did not land)
  DUPLICATE_ON_REPLAY  no fault at all; every repeated call lands again (would commit twice)

The service objects play the external world: they survive a simulated process crash because
the test keeps them while it throws the executor away.
"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .providers import AlreadyExists, Ambiguous, Permanent

DROP_RESPONSE = "drop_response"
FAIL_BEFORE_COMMIT = "fail_before_commit"
DUPLICATE_ON_REPLAY = "duplicate_on_replay"
MODES = (DROP_RESPONSE, FAIL_BEFORE_COMMIT, DUPLICATE_ON_REPLAY)


@dataclass
class FaultPlan:
    mode: str = DUPLICATE_ON_REPLAY
    ops: frozenset[str] | None = None      # None = every write op
    times: int = 1
    fired: list[str] = field(default_factory=list)

    def run(self, op: str, commit: Callable[[], Any]) -> Any:
        hit = self.mode != DUPLICATE_ON_REPLAY and self.times > 0 and (self.ops is None or op in self.ops)
        if not hit:
            return commit()
        self.times -= 1
        self.fired.append(op)
        if self.mode == FAIL_BEFORE_COMMIT:
            raise Ambiguous(f"{op}: timed out (nothing committed)")
        commit()
        raise Ambiguous(f"{op}: response lost (committed)")


class _Base:
    def __init__(self, faults: FaultPlan | None = None):
        self.faults = faults or FaultPlan()
        self.write_calls: list[str] = []
        self.read_calls: list[str] = []
        self._ids = itertools.count(1)

    def _write(self, op: str, commit: Callable[[], Any]) -> Any:
        self.write_calls.append(op)
        return self.faults.run(op, commit)


class FakeSlack(_Base):
    def __init__(self, faults: FaultPlan | None = None):
        super().__init__(faults)
        self.messages: dict[str, list[dict[str, Any]]] = {}

    async def post_message(self, channel, text, metadata, blocks=None):
        def commit():
            ts = f"{time.time():.6f}.{next(self._ids)}"
            msg = {"ts": ts, "text": text, "metadata": metadata, "blocks": blocks, "posted_at": time.time()}
            self.messages.setdefault(channel, []).append(msg)
            return {"ok": True, "ts": ts, "channel": channel}
        return self._write("post_message", commit)

    async def history(self, channel, oldest):
        self.read_calls.append("history")
        return [m for m in self.messages.get(channel, []) if oldest is None or m["posted_at"] >= oldest], True

    def count(self) -> int:
        return sum(len(v) for v in self.messages.values())


class FakeIssues(_Base):
    def __init__(self, faults: FaultPlan | None = None):
        super().__init__(faults)
        self.comments: dict[tuple[str, str], list[dict[str, Any]]] = {}

    async def create_comment(self, repo, issue, body):
        def commit():
            c = {"id": next(self._ids), "body": body, "html_url": f"https://tickets.example/{repo}/{issue}"}
            self.comments.setdefault((repo, str(issue)), []).append(c)
            return c
        return self._write("create_comment", commit)

    async def list_comments(self, repo, issue):
        self.read_calls.append("list_comments")
        return list(self.comments.get((repo, str(issue)), [])), True

    def count(self) -> int:
        return sum(len(v) for v in self.comments.values())


class FakeRepo(_Base):
    """A code host: refs, files per branch (each put = one commit), pull requests."""

    def __init__(self, faults: FaultPlan | None = None, base_files: dict[str, str] | None = None):
        super().__init__(faults)
        self.refs: dict[str, str] = {"main": "base000"}
        self.files: dict[str, dict[str, str]] = {"main": dict(base_files or {})}
        self.commits: list[dict[str, Any]] = []
        self.pulls: list[dict[str, Any]] = []
        self.forbidden_calls: list[str] = []

    async def ref_sha(self, repo, ref):
        self.read_calls.append("ref_sha")
        if ref not in self.refs:
            raise Permanent(f"no ref {ref}")
        return self.refs[ref]

    async def branch_head(self, repo, branch):
        self.read_calls.append("branch_head")
        return self.refs.get(branch)

    async def create_branch(self, repo, branch, sha):
        if branch in self.refs:
            self.write_calls.append("create_branch")
            raise AlreadyExists(f"reference {branch} already exists", status=422)

        def commit():
            self.refs[branch] = sha
            src = next((b for b, s in self.refs.items() if s == sha and b != branch), "main")
            self.files[branch] = dict(self.files.get(src, {}))
            return {"ref": branch, "sha": sha}
        return self._write("create_branch", commit)

    async def get_file(self, repo, path, ref):
        self.read_calls.append("get_file")
        content = self.files.get(ref, {}).get(path)
        return (content, f"blob-{hash(content) & 0xffff:x}") if content is not None else None

    async def put_file(self, repo, path, content, message, branch, blob_sha):
        if branch not in self.refs:
            raise Permanent(f"no branch {branch}")

        def commit():
            sha = f"c{next(self._ids):06d}"
            self.files[branch][path] = content
            self.refs[branch] = sha
            self.commits.append({"sha": sha, "branch": branch, "path": path, "message": message})
            return {"sha": sha}
        return self._write("put_file", commit)

    async def list_pulls(self, repo, head_branch):
        self.read_calls.append("list_pulls")
        return [p for p in self.pulls if p["head"] == head_branch]

    async def create_pull(self, repo, head, base, title, body):
        def commit():
            n = next(self._ids)
            pr = {"number": n, "head": head, "base": base, "title": title, "body": body, "state": "open",
                  "html_url": f"https://code.example/{repo}/pull/{n}"}
            self.pulls.append(pr)
            return pr
        return self._write("create_pull", commit)

    def counts(self) -> dict[str, int]:
        ours = [b for b in self.refs if b.startswith("nightwatch/")]
        return {"branches": len(ours), "commits": len(self.commits), "pulls": len(self.pulls)}

"""T7 (part 1): ledger, executor, reconciler and retry-policy behaviour of the effect system."""
from __future__ import annotations

import httpx
import pytest

from nightwatch import metrics
from nightwatch.effects import (DEFAULT_POLICIES, EffectExecutor, Outcome, Permission, PullRequestEffects,
                                RetryPolicy, SlackEffects, TicketCommentEffects, backoff_delay, branch_name,
                                delivery_id)
from nightwatch.effects.clients import GitHubClient, SlackWebClient
from nightwatch.effects.fakes import (DROP_RESPONSE, FAIL_BEFORE_COMMIT, FakeIssues, FakeRepo, FakeSlack,
                                      FaultPlan)
from nightwatch.effects.providers import Ambiguous, NotDelivered, Permanent, RateLimited

FAST = {k: p.with_(base_delay_s=0.0) for k, p in DEFAULT_POLICIES.items()}
SLACK_PAYLOAD = {"channel": "C1", "text": "Root cause: OOMKilled"}
TARGET = {"channel": "C1", "purpose": "report"}


def make(db, slack=None, issues=None, repo=None, **kw):
    provs = []
    if slack is not None:
        provs.append(SlackEffects(slack))
    if issues is not None:
        provs.append(TicketCommentEffects(issues))
    if repo is not None:
        provs.append(PullRequestEffects(repo))
    kw.setdefault("policies", FAST)
    kw.setdefault("inflight_stale_s", 0)
    return EffectExecutor(db, provs, **kw)


async def new_slack_effect(ex, authorize=True):
    eff = await ex.create_effect(1, "slack", TARGET, SLACK_PAYLOAD)
    if authorize:
        await ex.authorize(eff.delivery_id, by="oncall")
    return eff


# ------------------------------------------------------------------ identity
def test_delivery_id_is_deterministic_and_order_insensitive():
    a = delivery_id(7, "slack", {"channel": "C1", "purpose": "report"})
    assert a == delivery_id(7, "slack", {"purpose": "report", "channel": "C1"})
    assert a != delivery_id(8, "slack", {"channel": "C1", "purpose": "report"})
    assert a != delivery_id(7, "ticket_comment", {"channel": "C1", "purpose": "report"})
    assert branch_name(a) == f"nightwatch/effect-{a}"   # no timestamp in the branch name


async def test_create_is_idempotent(db):
    ex = make(db, slack=FakeSlack())
    e1 = await ex.create_effect(1, "slack", TARGET, SLACK_PAYLOAD)
    e2 = await ex.create_effect(1, "slack", TARGET, {"channel": "C1", "text": "different"})
    assert e1.id == e2.id
    assert await db.fetchval("SELECT count(*) FROM effects") == 1
    assert (await ex.ledger.load_payload(e1.delivery_id)) == SLACK_PAYLOAD   # first payload wins
    assert (e1.permission, e1.dispatch, e1.outcome) == ("pending", "not_started", "unobserved")


# ------------------------------------------------------------------ happy path + permission
async def test_happy_path_records_intent_then_success(db, journal):
    slack = FakeSlack()
    ex = make(db, slack=slack, journal=journal)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert (row.dispatch, row.outcome, row.attempts) == ("completed", "succeeded", 1)
    assert row.payload_hash and row.evidence["result"]["ts"]
    assert slack.count() == 1
    kinds = [e["kind"] for e in await journal.events(1)]
    assert kinds.index("effect.intent") < kinds.index("effect.outcome")
    assert metrics.get("effect_outcomes", kind="slack", outcome="succeeded") == 1
    # a second dispatch is a no-op
    await ex.dispatch_effect(eff.delivery_id)
    assert slack.count() == 1


async def test_pending_permission_never_dispatches(db):
    slack = FakeSlack()
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex, authorize=False)
    await ex.run_pending()
    assert slack.count() == 0 and (await ex.get(eff.delivery_id)).dispatch == "not_started"


async def test_permission_reverified_right_before_dispatch(db):
    slack = FakeSlack()
    verdict = {"v": Permission.AUTHORIZED}

    async def verify(row):
        return verdict["v"]

    ex = make(db, slack=slack, verify_permission=verify)
    eff = await new_slack_effect(ex)
    verdict["v"] = Permission.REVOKED          # changed while the effect sat in the queue
    row = await ex.dispatch_effect(eff.delivery_id)
    assert slack.write_calls == [] and row.permission == "revoked" and row.dispatch == "not_started"


async def test_permission_verifier_error_fails_closed_without_revoking(db):
    slack = FakeSlack()

    async def boom(row):
        raise RuntimeError("policy store down")

    ex = make(db, slack=slack, verify_permission=boom)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert slack.write_calls == [] and row.permission == "authorized" and row.dispatch == "not_started"


async def test_authorization_ttl_expires(db):
    slack = FakeSlack()
    ex = make(db, slack=slack)
    eff = await ex.create_effect(1, "slack", TARGET, SLACK_PAYLOAD)
    await ex.authorize(eff.delivery_id, by="oncall", ttl_s=0.0001)
    await db.execute("SELECT pg_sleep(0.01)")
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.permission == "expired" and slack.count() == 0


async def test_payload_tamper_fails_closed(db):
    slack = FakeSlack(FaultPlan(FAIL_BEFORE_COMMIT))
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    await ex.dispatch_effect(eff.delivery_id)              # unknown
    await ex.reconcile_effect(eff.delivery_id)             # absent -> rejected, retry due
    await db.execute("UPDATE blobs SET body='{\"channel\":\"C1\",\"text\":\"evil\"}'")
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.permission == "revoked" and slack.count() == 0


# ------------------------------------------------------------------ the two lost-response cases
async def test_response_lost_effect_landed(db):
    slack = FakeSlack(FaultPlan(DROP_RESPONSE))
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "unknown" and row.dispatch == "started" and slack.count() == 1
    assert metrics.get("effect_unknown_outstanding") == 1
    # unknown NEVER auto-retries a write
    for _ in range(3):
        await ex.dispatch_effect(eff.delivery_id)
    assert slack.write_calls == ["post_message"]
    row = await ex.reconcile_effect(eff.delivery_id)
    assert row.outcome == "succeeded" and row.dispatch == "completed"
    assert row.evidence["reconciled"] == "found" and row.evidence["result"]["ts"]
    assert row.lookups == 1 and row.attempts == 1 and slack.count() == 1
    assert metrics.get("effect_unknown_outstanding") == 0


async def test_response_lost_effect_did_not_land(db):
    slack = FakeSlack(FaultPlan(FAIL_BEFORE_COMMIT))
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "unknown" and slack.count() == 0
    row = await ex.reconcile_effect(eff.delivery_id)
    assert row.outcome == "rejected" and row.due_at is not None and row.evidence["reconciled"] == "absent"
    row = await ex.dispatch_effect(eff.delivery_id)          # retry allowed: look first, then write
    assert row.outcome == "succeeded" and row.attempts == 2 and slack.count() == 1
    assert row.lookups == 2                                  # reconciler lookup + look-before-retry


async def test_ambiguous_lookup_stays_unknown_then_flags_human(db):
    class BlindSlack(FakeSlack):
        async def history(self, channel, oldest):
            return [], False                                # scan incomplete: proves nothing

    slack = BlindSlack(FaultPlan(DROP_RESPONSE))
    ex = make(db, slack=slack, policies={"slack": FAST["slack"].with_(max_lookups=3)})
    eff = await new_slack_effect(ex)
    await ex.dispatch_effect(eff.delivery_id)
    for _ in range(3):
        row = await ex.reconcile_effect(eff.delivery_id)
    assert row.outcome == "unknown" and row.lookups == 3 and row.evidence.get("needs_human") is True
    await ex.run_pending()
    assert slack.count() == 1 and slack.write_calls == ["post_message"]
    row = await ex.resolve(eff.delivery_id, landed=True, note="saw it in #incidents")
    assert row.outcome == "succeeded"


async def test_lookup_exception_is_ambiguous(db):
    class BrokenSlack(FakeSlack):
        async def history(self, channel, oldest):
            raise RuntimeError("history api down")

    slack = BrokenSlack(FaultPlan(FAIL_BEFORE_COMMIT))
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    await ex.dispatch_effect(eff.delivery_id)
    row = await ex.reconcile_effect(eff.delivery_id)
    assert row.outcome == "unknown" and row.errors[-1]["where"] == "lookup"


# ------------------------------------------------------------------ retry policy
def test_backoff_is_bounded_jittered_and_honors_retry_after():
    p = RetryPolicy(replay="keyed", base_delay_s=2, max_delay_s=30)
    assert backoff_delay(1, p, rng=lambda: 1.0) == 2
    assert backoff_delay(3, p, rng=lambda: 1.0) == 8
    assert backoff_delay(20, p, rng=lambda: 1.0) == 30
    assert backoff_delay(3, p, rng=lambda: 0.0) == 0
    assert backoff_delay(1, p, retry_after=90, rng=lambda: 0.5) == 90   # Retry-After is a floor


class ScriptedSlack(FakeSlack):
    def __init__(self, errors):
        super().__init__()
        self.errors = list(errors)

    async def post_message(self, channel, text, metadata):
        if self.errors:
            self.write_calls.append("post_message")
            raise self.errors.pop(0)
        return await super().post_message(channel, text, metadata)


async def test_rate_limit_schedules_retry_after(db):
    slack = ScriptedSlack([RateLimited("429", status=429, retry_after=45)])
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "rejected" and row.dispatch == "completed"
    wait = (row.due_at - row.updated_at).total_seconds()
    assert 44 <= wait <= 46
    await ex.run_pending()                                     # not due yet
    assert slack.count() == 0
    await db.execute("UPDATE effects SET due_at = clock_timestamp()")
    await ex.run_pending()
    row = await ex.get(eff.delivery_id)
    assert row.outcome == "succeeded" and slack.count() == 1
    assert row.attempts == 2 and len(row.errors) == 1 and row.errors[0]["class"] == "RateLimited"


async def test_permanent_error_stops_retries(db):
    slack = ScriptedSlack([Permanent("channel_not_found", status=404)])
    ex = make(db, slack=slack)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "rejected" and row.due_at is None and row.is_final
    await ex.run_pending()
    assert len(slack.write_calls) == 1


async def test_retries_stop_at_max_attempts(db):
    slack = ScriptedSlack([NotDelivered("refused")] * 10)
    ex = make(db, slack=slack, policies={"slack": FAST["slack"].with_(max_attempts=3)})
    eff = await new_slack_effect(ex)
    for _ in range(6):
        await ex.run_pending()
    row = await ex.get(eff.delivery_id)
    assert row.attempts == 3 and row.outcome == "rejected" and row.due_at is None
    assert row.evidence.get("needs_human") is True and len(slack.write_calls) == 3


async def test_one_attempt_policy_never_auto_retries(db):
    slack = FakeSlack(FaultPlan(FAIL_BEFORE_COMMIT))
    ex = make(db, slack=slack, policies={"slack": RetryPolicy(replay="one_attempt", max_attempts=1)})
    eff = await new_slack_effect(ex)
    for _ in range(3):
        await ex.run_pending()
    row = await ex.get(eff.delivery_id)
    assert row.outcome == "rejected" and row.due_at is None and slack.count() == 0
    await ex.resolve(eff.delivery_id, landed=False, note="re-arm once")   # a human re-arms it
    await ex.run_pending()
    assert (await ex.get(eff.delivery_id)).outcome == "succeeded" and slack.count() == 1


async def test_live_inflight_attempt_is_not_declared_crashed(db):
    slack = FakeSlack()
    ex = make(db, slack=slack, inflight_stale_s=3600)
    eff = await new_slack_effect(ex)
    await db.execute("UPDATE effects SET dispatch='started', attempts=1")   # another worker mid-call
    await ex.run_pending()
    row = await ex.get(eff.delivery_id)
    assert row.outcome == "unobserved" and slack.count() == 0


async def test_errors_and_lookups_counted_separately(db):
    issues = FakeIssues(FaultPlan(FAIL_BEFORE_COMMIT))
    ex = make(db, issues=issues)
    eff = await ex.create_effect(1, "ticket_comment", {"repo": "o/r", "issue": 5},
                                 {"repo": "o/r", "issue": 5, "body": "Findings attached"})
    await ex.authorize(eff.delivery_id, by="oncall")
    for _ in range(3):
        await ex.run_pending()
    row = await ex.get(eff.delivery_id)
    assert row.outcome == "succeeded" and issues.count() == 1
    assert row.attempts == 2 and row.lookups == 2 and len(row.errors) == 1
    assert metrics.get("effect_errors", kind="ticket_comment", error="Ambiguous") == 1
    assert metrics.get("effect_lookups", kind="ticket_comment", result="absent") == 1


# ------------------------------------------------------------------ PR specifics
async def test_pr_branch_exists_with_foreign_head_is_permanent(db):
    repo = FakeRepo()
    ex = make(db, repo=repo)
    payload = {"repo": "o/r", "base": "main", "title": "Raise memory limit", "body": "b",
               "files": {"k8s/deploy.yaml": "memory: 1Gi\n"}}
    eff = await ex.create_effect(1, "pull_request", {"repo": "o/r", "key": "fix"}, payload)
    await ex.authorize(eff.delivery_id, by="oncall")
    repo.refs[branch_name(eff.delivery_id)] = "someone-elses-commit"
    repo.files[branch_name(eff.delivery_id)] = {}
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "rejected" and row.due_at is None and repo.counts()["pulls"] == 0


async def test_pr_closed_by_human_is_not_reopened(db):
    repo = FakeRepo()
    ex = make(db, repo=repo)
    payload = {"repo": "o/r", "base": "main", "title": "t", "body": "b", "files": {"a.txt": "x"}}
    eff = await ex.create_effect(1, "pull_request", {"repo": "o/r", "key": "fix"}, payload)
    await ex.authorize(eff.delivery_id, by="oncall")
    await db.execute("UPDATE effects SET step='commit'")
    repo.refs[branch_name(eff.delivery_id)] = "base000"
    repo.files[branch_name(eff.delivery_id)] = {"a.txt": "x"}
    repo.pulls.append({"number": 9, "head": branch_name(eff.delivery_id), "state": "closed", "html_url": "u"})
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == "succeeded" and row.evidence["result"]["state"] == "closed" and len(repo.pulls) == 1


# ------------------------------------------------------------------ real clients (mock transport only)
async def test_slack_client_embeds_metadata_and_maps_errors():
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if req.url.path.endswith("chat.postMessage"):
            return httpx.Response(200, json={"ok": True, "ts": "1.2", "channel": "C1"})
        return httpx.Response(503)

    c = SlackWebClient("xoxb-test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                             base_url="https://slack.test/api"))
    res = await c.post_message("C1", "hi", {"event_type": "nightwatch_effect", "event_payload": {"delivery_id": "d"}})
    assert res["ts"] == "1.2" and b"nightwatch_effect" in seen[0].content
    with pytest.raises(Ambiguous):
        await c.history("C1", None)


async def test_github_client_refuses_merge_and_maps_statuses():
    def handler(req: httpx.Request):
        if req.url.path.endswith("/comments") and req.method == "POST":
            return httpx.Response(429, headers={"Retry-After": "7"})
        if req.url.path.endswith("/git/refs"):
            return httpx.Response(422, json={"message": "Reference already exists"})
        return httpx.Response(404)

    gh = GitHubClient("ghp-test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                           base_url="https://gh.test"))
    with pytest.raises(Permanent):
        await gh._req("PUT", "/repos/o/r/pulls/3/merge")
    with pytest.raises(Permanent):
        await gh._req("POST", "/repos/o/r/pulls/3/reviews", json={"event": "APPROVE"})
    with pytest.raises(RateLimited) as ei:
        await gh.create_comment("o/r", 1, "x")
    assert ei.value.retry_after == 7
    from nightwatch.effects import AlreadyExists
    with pytest.raises(AlreadyExists):
        await gh.create_branch("o/r", "b", "sha")
    assert await gh.branch_head("o/r", "missing") is None


# ------------------------------------------------------------------ provider call deadline
async def test_a_provider_call_past_its_deadline_is_unknown_not_resent(db):
    """A send that hangs is cut at the call deadline and recorded `unknown` (it may have landed), so it finishes
    before any recoverer could declare the attempt crashed, and nothing re-sends it blindly."""
    import asyncio

    class SlowSlack(FakeSlack):
        async def post_message(self, channel, text, metadata, blocks=None):
            await asyncio.sleep(5)
            return await super().post_message(channel, text, metadata, blocks)

    slack = SlowSlack()
    ex = make(db, slack=slack, call_deadline_s=0.2)
    eff = await new_slack_effect(ex)
    row = await ex.dispatch_effect(eff.delivery_id)
    assert row.outcome == Outcome.UNKNOWN and "exceeded" in row.errors[-1]["message"]
    await ex.run_pending()
    assert slack.count() == 0


def test_stale_threshold_must_cover_the_call_deadline(db):
    with pytest.raises(ValueError):
        EffectExecutor(db, [SlackEffects(FakeSlack())], inflight_stale_s=40, call_deadline_s=30)
    EffectExecutor(db, [SlackEffects(FakeSlack())])           # production defaults: 120 s stale, 30 s per call

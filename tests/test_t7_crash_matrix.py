"""T7: crash-injection matrix. Effect kind x fake provider mode x crash point (x faulted PR step).

Each case: a first executor dispatches and (maybe) "dies" at the named point; a FRESH executor on
the same database then runs recovery passes until the effect settles. The fake service plays the
outside world and survives the crash. Every case must end with EXACTLY ONE landed effect and the
ledger saying `succeeded`, whatever the mode:
  drop_response        response lost, effect landed      -> found by the reconciler, never re-sent
  fail_before_commit   response lost, effect did not land -> proven absent, retried once
  duplicate_on_replay  provider would happily land it twice -> executor must never call twice
"""
from __future__ import annotations

import pytest

from nightwatch.effects import (DEFAULT_POLICIES, PR_POINTS, SINGLE_STEP_POINTS, CrashInjector, EffectExecutor,
                                PullRequestEffects, SimulatedCrash, SlackEffects, TicketCommentEffects,
                                branch_name, ticket_marker)
from nightwatch.effects.fakes import (DROP_RESPONSE, DUPLICATE_ON_REPLAY, FAIL_BEFORE_COMMIT, MODES, FakeIssues,
                                      FakeRepo, FakeSlack, FaultPlan)

FAST = {k: p.with_(base_delay_s=0.0) for k, p in DEFAULT_POLICIES.items()}
MAX_PASSES = 6


def _executor(db, kind, service, crash=None):
    adapter = {"slack": SlackEffects, "ticket_comment": TicketCommentEffects,
               "pull_request": PullRequestEffects}[kind](service)
    # inflight_stale_s=0: the "dead" worker is gone, so its started attempt is immediately stale.
    return EffectExecutor(db, [adapter], policies=FAST, crash_hook=crash, inflight_stale_s=0)


def _spec(kind):
    if kind == "slack":
        return {"channel": "C-incidents", "purpose": "report"}, {"channel": "C-incidents", "text": "RCA: OOMKilled"}
    if kind == "ticket_comment":
        return {"repo": "acme/ops", "issue": 42}, {"repo": "acme/ops", "issue": 42, "body": "Findings: memory limit"}
    return ({"repo": "acme/api", "base": "main", "key": "raise-memory"},
            {"repo": "acme/api", "base": "main", "title": "Raise memory limit for checkout",
             "body": "Proposed by NightWatch; needs human review.",
             "files": {"k8s/checkout.yaml": "resources:\n  limits:\n    memory: 1Gi\n",
                       "NOTES.md": "memory raised after OOMKilled\n"}})


async def _run_case(db, kind, service, point, must_fire=True):
    """The injector is shared by every incarnation, so the process dies the FIRST time `point` is
    reached, whether in the original dispatch or during a later recovery pass."""
    target, payload = _spec(kind)
    crash = CrashInjector(point)
    ex = _executor(db, kind, service, crash)
    eff = await ex.create_effect(101, kind, target, payload, incident_id=None)
    await ex.authorize(eff.delivery_id, by="oncall")
    try:
        await ex.dispatch_effect(eff.delivery_id)
    except SimulatedCrash:
        ex = _executor(db, kind, service, crash)     # restart: fresh executor, same DB, same outside world
    for _ in range(MAX_PASSES):
        try:
            await ex.run_pending()
        except SimulatedCrash:
            ex = _executor(db, kind, service, crash)
            continue
        row = await ex.get(eff.delivery_id)
        if row.is_final:
            break
    if point is not None and must_fire:
        assert crash.fired == 1, f"crash point {point} never reached: {crash.reached}"
    return row


def _single_cases():
    for mode in MODES:
        for point in (None,) + SINGLE_STEP_POINTS:
            yield mode, point


@pytest.mark.parametrize("kind", ["slack", "ticket_comment"])
@pytest.mark.parametrize("mode,point", list(_single_cases()))
async def test_single_step_effect_lands_exactly_once(db, kind, mode, point):
    service = FakeSlack(FaultPlan(mode)) if kind == "slack" else FakeIssues(FaultPlan(mode))
    row = await _run_case(db, kind, service, point)

    assert service.count() == 1, f"{service.count()} effects landed (writes: {service.write_calls})"
    assert (row.outcome, row.dispatch) == ("succeeded", "completed")
    if kind == "slack":
        md = next(iter(service.messages.values()))[0]["metadata"]
        assert md["event_payload"]["delivery_id"] == row.delivery_id
    else:
        assert ticket_marker(row.delivery_id) in next(iter(service.comments.values()))[0]["body"]
    # landed-but-lost must never be written again; not-landed is written exactly twice
    expected_writes = 2 if mode == FAIL_BEFORE_COMMIT else 1
    assert len(service.write_calls) == expected_writes
    if mode == DROP_RESPONSE:
        assert row.evidence.get("reconciled") == "found"   # response lost, effect landed
    if mode == FAIL_BEFORE_COMMIT:
        assert row.evidence.get("reconciled") == "absent"   # response lost, effect did not land


PR_OPS = ("create_branch", "put_file", "create_pull")


def _pr_cases():
    for point in (None,) + PR_POINTS:
        yield DUPLICATE_ON_REPLAY, None, point
        for mode in (DROP_RESPONSE, FAIL_BEFORE_COMMIT):
            for op in PR_OPS:
                yield mode, op, point


@pytest.mark.parametrize("mode,op,point", list(_pr_cases()))
async def test_pull_request_lands_exactly_once(db, mode, op, point):
    repo = FakeRepo(FaultPlan(mode, ops=frozenset({op}) if op else None),
                    base_files={"k8s/checkout.yaml": "resources:\n  limits:\n    memory: 512Mi\n"})
    # One combination never passes through that point, by design: the branch create landed but its
    # response was lost, so the RECONCILER (not a dispatch) confirms the branch step.
    unreachable = (mode, op, point) == (DROP_RESPONSE, "create_branch", "step:branch:after_record")
    row = await _run_case(db, "pull_request", repo, point, must_fire=not unreachable)

    assert repo.counts() == {"branches": 1, "commits": 2, "pulls": 1}, (repo.counts(), repo.write_calls)
    assert (row.outcome, row.dispatch, row.step) == ("succeeded", "completed", "open_pr")
    branch = branch_name(row.delivery_id)
    assert repo.pulls[0]["head"] == branch and repo.pulls[0]["state"] == "open"
    assert repo.files[branch]["k8s/checkout.yaml"].endswith("1Gi\n")
    assert ticket_marker(row.delivery_id) in repo.pulls[0]["body"]
    assert "merge" not in " ".join(repo.write_calls)         # comment/propose only, never merge


async def test_matrix_covers_eight_named_points():
    assert len(PR_POINTS) == 8 and len(set(PR_POINTS)) == 8


async def test_pr_resumes_from_last_confirmed_step(db):
    """Crash right after the branch step is recorded: the resume must not touch the branch again."""
    repo = FakeRepo()
    row = await _run_case(db, "pull_request", repo, "step:branch:after_record")
    assert repo.write_calls.count("create_branch") == 1
    assert row.evidence["steps"]["branch"]["branch"] == branch_name(row.delivery_id)
    assert repo.counts() == {"branches": 1, "commits": 2, "pulls": 1}

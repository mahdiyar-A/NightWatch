"""Effect executor: writes to the outside world that survive retries, crashes and lost responses.

The protocol for every attempt:
  1. lock the row; refuse if the outcome is `unknown` (never auto-retry a write we cannot see);
  2. re-verify permission right now (it may have been revoked or expired while queued);
  3. COMMIT `dispatch=started` + payload hash + attempt number  (intent before call);
  4. run the provider steps from the last confirmed `effects.step`;
  5. write the outcome: succeeded / accepted / rejected (+ due_at if a retry is allowed) / unknown.

A crash anywhere leaves a row the next process can interpret without guessing:
  not_started                     -> dispatch normally
  started + unobserved            -> the process died mid-call: becomes `unknown`
  unknown                         -> reconciler queries the provider by delivery id:
                                       found -> succeeded, absent -> rejected (+retry), ambiguous -> stays
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Awaitable, Callable, Iterable

from .. import metrics
from ..db import Database
from ..journal import Journal
from .crash import (AFTER_INTENT, AFTER_OUTCOME_WRITE, AFTER_PROVIDER_CALL, BEFORE_INTENT, CrashHook,
                    step_after_call, step_after_record)
from .ledger import EffectRow, Ledger, Outcome, Permission, payload_hash, payload_uri
from .policy import RetryPolicy, backoff_delay, policy_for
from .providers import (AlreadyExists, Ambiguous, EffectProvider, NotDelivered, Permanent, Probe,
                        ProviderError, Receipt)

log = logging.getLogger("nightwatch.effects")

# Returns the permission the effect should have NOW (authorized | revoked | expired).
PermissionVerifier = Callable[[EffectRow], Awaitable[str]]


def _err(step: str | None, e: BaseException, where: str) -> dict[str, Any]:
    return {"where": where, "step": step, "class": type(e).__name__, "message": str(e)[:300],
            "status": getattr(e, "status", None), "retry_after": getattr(e, "retry_after", None)}


class EffectExecutor:
    def __init__(self, db: Database, providers: Iterable[EffectProvider] | dict[str, EffectProvider], *,
                 journal: Journal | None = None, policies: dict[str, RetryPolicy] | None = None,
                 verify_permission: PermissionVerifier | None = None, crash_hook: CrashHook | None = None,
                 inflight_stale_s: float = 120.0, call_deadline_s: float = 30.0,
                 rng: Callable[[], float] = random.random):
        self.db = db
        self.ledger = Ledger(db)
        self.providers = dict(providers) if isinstance(providers, dict) else {p.kind: p for p in providers}
        self.journal = journal
        self.policies = policies or {}
        self.verify_permission = verify_permission
        self._crash_hook = crash_hook
        # A started attempt younger than this may still be running in another live worker; only
        # older ones are declared crashed. Must exceed the longest provider call.
        self.inflight_stale_s = inflight_stale_s
        # Hard cap on one provider call. A transport timeout bounds each phase, not the whole call; this bounds the
        # whole call, so a live attempt always records its outcome before it can be declared crashed. 0 means
        # "the other worker is already dead" (tests, chaos) and skips the check.
        if 0 < inflight_stale_s < 2 * call_deadline_s:
            raise ValueError(f"inflight_stale_s ({inflight_stale_s}) must be at least twice call_deadline_s ({call_deadline_s})")
        self.call_deadline_s = call_deadline_s
        self.rng = rng

    # ------------------------------------------------------------------ helpers
    def _crash(self, point: str) -> None:
        if self._crash_hook is not None:
            self._crash_hook(point)

    def policy(self, kind: str) -> RetryPolicy:
        return policy_for(kind, self.policies)

    async def _j(self, row: EffectRow, kind: str, **payload: Any) -> None:
        if self.journal is not None:
            await self.journal.append(row.run_id, f"effect.{kind}", {
                "delivery_id": row.delivery_id, "kind": row.kind, "permission": row.permission,
                "dispatch": row.dispatch, "outcome": row.outcome, "step": row.step,
                "attempts": row.attempts, **payload})

    async def get(self, did: str) -> EffectRow | None:
        return await self.ledger.get(did)

    # ------------------------------------------------------------------ create / permission
    async def create_effect(self, run_id: int, kind: str, target: dict[str, Any], payload: dict[str, Any], *,
                            incident_id: int | None = None, stable_target: Any = None) -> EffectRow:
        """Record the intent to have an effect. Idempotent per (run, kind, stable target)."""
        row, created = await self.ledger.insert(run_id=run_id, kind=kind, target=target, payload=payload,
                                                incident_id=incident_id, stable_target=stable_target)
        if created:
            metrics.inc("effects_created", kind=kind)
            await self._j(row, "created", payload_hash=payload_hash(payload))
        return row

    async def authorize(self, did: str, by: str, ttl_s: float | None = None) -> EffectRow | None:
        now = await self.db.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
        auth = {"by": by, "at": now, "expires_epoch": (now + ttl_s) if ttl_s else None}
        row = await self.ledger.set_permission(did, Permission.AUTHORIZED, (Permission.PENDING, Permission.EXPIRED),
                                               {"authorization": auth})
        if row:
            await self._j(row, "permission", by=by)
        return row

    async def revoke(self, did: str, by: str, reason: str = "") -> EffectRow | None:
        row = await self.ledger.set_permission(did, Permission.REVOKED, (Permission.PENDING, Permission.AUTHORIZED),
                                               {"revocation": {"by": by, "reason": reason}})
        if row:
            await self._j(row, "permission", by=by, reason=reason)
        return row

    async def _current_permission(self, row: EffectRow, now_epoch: float) -> tuple[str, str]:
        """(permission, reason). Fail CLOSED: a verifier error means 'do not dispatch now'."""
        if row.permission != Permission.AUTHORIZED:
            return row.permission, "ledger"
        exp = ((row.evidence or {}).get("authorization") or {}).get("expires_epoch")
        if exp is not None and now_epoch >= float(exp):
            return Permission.EXPIRED, "authorization ttl elapsed"
        if self.verify_permission is not None:
            try:
                verdict = await self.verify_permission(row)
            except Exception as e:  # fail closed, but do not record a revocation we did not observe
                metrics.inc("effect_permission_check_errors", kind=row.kind)
                log.warning("permission verifier failed for %s: %s", row.kind, type(e).__name__)
                return "unverifiable", "verifier error"
            if verdict != Permission.AUTHORIZED:
                return verdict if verdict in Permission.ALL else Permission.REVOKED, "re-verification"
        return Permission.AUTHORIZED, ""

    # ------------------------------------------------------------------ dispatch
    async def dispatch_effect(self, did: str) -> EffectRow:
        """Attempt the effect once (resuming multi-step effects). Never raises provider errors."""
        row = await self.ledger.get(did)
        if row is None:
            raise KeyError(did)
        provider = self.providers.get(row.kind)
        if provider is None:   # fail closed: no adapter, no write
            metrics.inc("effect_dispatch_skipped", kind=row.kind, reason="no_provider")
            return row
        policy = self.policy(row.kind)

        self._crash(BEFORE_INTENT)
        skip: str | None = None
        async with self.db.transaction() as c:
            row = await self.ledger.lock(c, did)
            now_epoch = await c.fetchval("SELECT extract(epoch FROM clock_timestamp())::float8")
            skip = self._why_not_start(row, now_epoch)
            if skip is None:
                perm, why = await self._current_permission(row, now_epoch)
                if perm in (Permission.REVOKED, Permission.EXPIRED):
                    row = await self.ledger.set_permission(
                        did, perm, (Permission.AUTHORIZED,), {"permission_change": why}, conn=c) or row
                    skip = f"permission_{perm}"
                elif perm != Permission.AUTHORIZED:
                    skip = "permission_unverifiable"
            if skip is None:
                body = await c.fetchval("SELECT body FROM blobs WHERE uri=$1", payload_uri(did))
                payload = json.loads(body) if body is not None else None
                phash = payload_hash(payload) if payload is not None else None
                if payload is None or (row.payload_hash and row.payload_hash != phash):
                    # Fail closed: never send something other than what was hashed at first intent.
                    row = await self.ledger.set_permission(
                        did, Permission.REVOKED, (Permission.AUTHORIZED,),
                        {"permission_change": "payload missing or changed since first intent"}, conn=c) or row
                    skip = "payload_integrity"
                else:
                    row = await self.ledger.begin_attempt(c, row, phash)
        if skip is not None:
            metrics.inc("effect_dispatch_skipped", kind=row.kind, reason=skip)
            return row

        metrics.inc("effect_attempts", kind=row.kind)
        await self._j(row, "intent", payload_hash=row.payload_hash)
        self._crash(AFTER_INTENT)
        look_first = policy.lookup_before_retry and row.attempts > 1
        return await self._run_steps(row, provider, policy, payload, look_first)

    @staticmethod
    def _why_not_start(row: EffectRow, now_epoch: float) -> str | None:
        if row.permission != Permission.AUTHORIZED:
            return f"permission_{row.permission}"
        if row.outcome == Outcome.UNKNOWN:
            metrics.inc("effect_unknown_refused", kind=row.kind)
            return "unknown_needs_reconcile"      # the rule: unknown NEVER auto-retries a write
        if row.dispatch == "started":
            return "in_flight"
        if row.outcome in (Outcome.SUCCEEDED, Outcome.ACCEPTED):
            return "done"
        if row.outcome == Outcome.REJECTED:
            if row.due_at is None:
                return "final"
            if row.due_at.timestamp() > now_epoch:
                return "not_due"
            return None
        if row.dispatch == "not_started" and row.outcome == Outcome.UNOBSERVED:
            return None
        return "unexpected_state"

    async def _run_steps(self, row: EffectRow, provider: EffectProvider, policy: RetryPolicy,
                         payload: dict[str, Any], look_first: bool) -> EffectRow:
        steps = provider.steps
        start = steps.index(row.step) + 1 if row.step in steps else 0
        if start >= len(steps):   # every step was confirmed earlier; only the outcome write was missing
            new = await self.ledger.record_outcome(row, Outcome.SUCCEEDED, evidence={"resumed_complete": True})
            return await self._after_outcome(row, new)

        for i in range(start, len(steps)):
            step, final = steps[i], i == len(steps) - 1
            receipt: Receipt | None = None
            err: BaseException | None = None
            if look_first:
                probe = await self._safe_probe(provider, step, row, payload)
                await self.ledger.count_lookup(row)
                if probe.state == "found":
                    receipt = Receipt({**probe.evidence, "found_by_lookup": True})
                elif probe.state == "ambiguous":
                    new = await self.ledger.record_outcome(
                        row, Outcome.UNKNOWN, error={"where": "lookup", "step": step, **probe.evidence})
                    return await self._after_outcome(row, new)
            if receipt is None:
                try:
                    receipt = await asyncio.wait_for(provider.apply(step, row, payload), self.call_deadline_s)
                except ProviderError as e:
                    err = e
                except TimeoutError:
                    # The request may have reached the service: unknown, reconciled by lookup, never resent blindly.
                    err = Ambiguous(f"provider call exceeded {self.call_deadline_s:g}s")
                except Exception as e:
                    # A client bug after bytes may have left: we cannot claim it did not land.
                    err = Ambiguous(f"unexpected {type(e).__name__}: {e}")
            self._crash(AFTER_PROVIDER_CALL if final else step_after_call(step))

            if err is not None:
                return await self._record_failure(row, step, err, policy)
            if final:
                outcome = Outcome.SUCCEEDED if receipt.confirmed else Outcome.ACCEPTED
                # An unconfirmed receipt (accepted, not yet verifiable) must NOT mark the final step confirmed,
                # or reconciliation would skip the lookup and report success it never verified.
                new = await self.ledger.record_outcome(row, outcome, step=step if receipt.confirmed else None,
                                                       evidence={"result": receipt.evidence})
                return await self._after_outcome(row, new)
            new = await self.ledger.record_step(row, step, receipt.evidence)
            if new is None:   # a recoverer declared this attempt crashed; it owns the row now
                return await self.ledger.get(row.delivery_id)
            row = new
            await self._j(row, "step", confirmed=step)
            self._crash(step_after_record(step))
        raise AssertionError("unreachable")

    async def _record_failure(self, row: EffectRow, step: str, err: BaseException,
                              policy: RetryPolicy) -> EffectRow:
        if isinstance(err, AlreadyExists):   # adapter could not prove the existing object is ours
            err = Permanent(str(err), status=getattr(err, "status", None))
        metrics.inc("effect_errors", kind=row.kind, error=type(err).__name__)
        e = _err(step, err, "dispatch")
        if isinstance(err, NotDelivered):
            retry = self._retry_in(row, policy, err.retry_after)
            new = await self.ledger.record_outcome(row, Outcome.REJECTED, error=e, retry_in_s=retry,
                                                   evidence={} if retry is not None else {"needs_human": True})
        elif isinstance(err, Permanent):
            new = await self.ledger.record_outcome(row, Outcome.REJECTED, error=e,
                                                   evidence={"final_reason": str(err)[:300]})
        else:   # Ambiguous or anything else: we do not know whether it landed
            new = await self.ledger.record_outcome(row, Outcome.UNKNOWN, error=e)
        return await self._after_outcome(row, new)

    def _retry_in(self, row: EffectRow, policy: RetryPolicy, retry_after: float | None) -> float | None:
        if not policy.auto_retry or row.attempts >= policy.max_attempts:
            return None
        metrics.inc("effect_retries_scheduled", kind=row.kind)
        return backoff_delay(row.attempts, policy, retry_after, self.rng)

    async def _after_outcome(self, row: EffectRow, new: EffectRow | None) -> EffectRow:
        if new is None:   # lost the guarded race (recovered meanwhile): report what the ledger says
            new = await self.ledger.get(row.delivery_id)
        else:
            await self._j(new, "outcome")
        await self.ledger.refresh_gauges()
        self._crash(AFTER_OUTCOME_WRITE)
        return new

    @staticmethod
    async def _safe_probe(provider: EffectProvider, step: str, row: EffectRow, payload: dict[str, Any]) -> Probe:
        try:
            return await provider.probe(step, row, payload)
        except Exception as e:   # a failed lookup proves nothing
            return Probe.ambiguous(reason=f"lookup error {type(e).__name__}: {str(e)[:200]}")

    # ------------------------------------------------------------------ reconcile
    async def reconcile_effect(self, did: str) -> EffectRow:
        """Query the provider by delivery id for an unknown (or accepted) effect. Read-only."""
        row = await self.ledger.get(did)
        if row is None:
            raise KeyError(did)
        if row.outcome not in (Outcome.UNKNOWN, Outcome.ACCEPTED):
            return row
        provider = self.providers.get(row.kind)
        if provider is None:
            return row
        policy = self.policy(row.kind)
        if policy.lookup_settle_s > 0:
            age = await self.db.fetchval(
                "SELECT extract(epoch FROM clock_timestamp() - updated_at)::float8 FROM effects WHERE id=$1", row.id)
            if age is not None and age < policy.lookup_settle_s:
                return row
        payload = await self.ledger.load_payload(did) or {}
        steps = provider.steps
        start = steps.index(row.step) + 1 if row.step in steps else 0
        if start >= len(steps):
            new = await self.ledger.record_lookup(row, outcome=Outcome.SUCCEEDED, evidence={"reconciled": "all steps"})
            return await self._after_lookup(row, new, "found")

        for i in range(start, len(steps)):
            step, final = steps[i], i == len(steps) - 1
            probe = await self._safe_probe(provider, step, row, payload)
            metrics.inc("effect_lookups", kind=row.kind, result=probe.state)
            if probe.state == "found":
                if not final:
                    row = await self.ledger.advance_step(row, step, {**probe.evidence, "found_by_lookup": True}) or row
                    continue
                new = await self.ledger.record_lookup(row, outcome=Outcome.SUCCEEDED, step=step,
                                                      evidence={"result": probe.evidence, "reconciled": "found"})
                return await self._after_lookup(row, new, "found")
            if probe.state == "absent":
                if row.outcome == Outcome.ACCEPTED:   # acked by the provider; absence may be lag
                    new = await self.ledger.record_lookup(row, outcome=None, evidence={"last_lookup": "absent"})
                    return await self._after_lookup(row, new, "absent")
                retry = self._retry_in(row, policy, None)
                ev = {"reconciled": "absent", "absent_step": step, "lookup": probe.evidence}
                if retry is None:
                    ev["needs_human"] = True
                new = await self.ledger.record_lookup(row, outcome=Outcome.REJECTED, evidence=ev, retry_in_s=retry)
                return await self._after_lookup(row, new, "absent")
            # ambiguous: stays unknown; after max_lookups a human is asked
            flag = row.lookups + 1 >= policy.max_lookups
            new = await self.ledger.record_lookup(
                row, outcome=None, error={"where": "lookup", "step": step, **probe.evidence},
                evidence={"needs_human": True} if flag else {})
            if flag:
                metrics.inc("effect_needs_human", kind=row.kind)
            return await self._after_lookup(row, new, "ambiguous")
        raise AssertionError("unreachable")

    async def _after_lookup(self, row: EffectRow, new: EffectRow | None, result: str) -> EffectRow:
        if new is None:
            new = await self.ledger.get(row.delivery_id)
        else:
            await self._j(new, "reconciled", result=result)
        await self.ledger.refresh_gauges()
        return new

    # ------------------------------------------------------------------ recovery loop
    async def recover_in_flight(self) -> list[EffectRow]:
        rows = await self.ledger.mark_inflight_unknown(self.inflight_stale_s)
        for r in rows:
            await self._j(r, "recovered_inflight")
        return rows

    async def resolve(self, did: str, landed: bool, note: str) -> EffectRow | None:
        """Human answer for an effect stuck in unknown (or a final rejection to re-arm once)."""
        row = await self.ledger.resolve_by_human(did, landed, note)
        if row:
            await self._j(row, "human_resolution", landed=landed, note=note)
            await self.ledger.refresh_gauges()
        return row

    async def run_pending(self, limit: int = 50) -> dict[str, int]:
        """One pass: declare crashed attempts unknown -> reconcile unknowns -> dispatch what is due.
        One misbehaving effect never blocks the others (errors are logged and counted)."""
        summary = {"recovered": 0, "reconciled": 0, "dispatched": 0, "errors": 0}
        summary["recovered"] = len(await self.recover_in_flight())
        for did in await self.ledger.needing_reconcile(limit):
            try:
                await self.reconcile_effect(did)
                summary["reconciled"] += 1
            except Exception:
                summary["errors"] += 1
                metrics.inc("effect_loop_errors", phase="reconcile")
                log.exception("reconcile failed")
        for did in await self.ledger.due_for_dispatch(limit):
            try:
                await self.dispatch_effect(did)
                summary["dispatched"] += 1
            except Exception:
                summary["errors"] += 1
                metrics.inc("effect_loop_errors", phase="dispatch")
                log.exception("dispatch failed")
        await self.ledger.refresh_gauges()
        return summary

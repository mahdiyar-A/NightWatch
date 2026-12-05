"""The effect ledger: the `effects` table as a state machine with three independent axes.

    permission  pending -> authorized -> expired | revoked        (may we write at all?)
    dispatch    not_started -> started -> completed               (did we try to write?)
    outcome     unobserved | accepted | succeeded | rejected | unknown   (what happened?)

Keeping the axes separate is what makes crash recovery decidable: "dispatch=started,
outcome=unobserved" can only mean the process died mid-call, so it becomes `unknown` and is
reconciled by looking at the provider, never by blindly writing again.

Every transition is a guarded UPDATE (state checked in the WHERE clause), so two workers
racing on one row cannot both win. Times come from the database clock.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import asyncpg

from .. import metrics
from ..db import Database
from ..util import canonical_json, sha256_hex


class Permission:
    PENDING = "pending"
    AUTHORIZED = "authorized"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ALL = (PENDING, AUTHORIZED, EXPIRED, REVOKED)


class Dispatch:
    NOT_STARTED = "not_started"
    STARTED = "started"
    COMPLETED = "completed"
    ALL = (NOT_STARTED, STARTED, COMPLETED)


class Outcome:
    UNOBSERVED = "unobserved"
    ACCEPTED = "accepted"      # provider acknowledged but gave no checkable reference
    SUCCEEDED = "succeeded"    # landed, with evidence
    REJECTED = "rejected"      # provably did not land (retry may be scheduled via due_at)
    UNKNOWN = "unknown"        # may or may not have landed: reconcile before anything else
    ALL = (UNOBSERVED, ACCEPTED, SUCCEEDED, REJECTED, UNKNOWN)


# Fixed namespace: delivery ids must be identical across processes, hosts and releases.
NAMESPACE = uuid.UUID("6f1c2a52-4f0e-5b7e-9a51-6e1d3b0c7a10")
MAX_ERRORS_KEPT = 20


def delivery_id(run_id: int, kind: str, stable_target: Any) -> str:
    """uuid5(NAMESPACE, "run_id:kind:stable_target"). No clocks, no randomness: a retry, a
    restarted worker and a second replica all derive the same id for the same logical effect."""
    target = stable_target if isinstance(stable_target, str) else canonical_json(stable_target)
    return str(uuid.uuid5(NAMESPACE, f"{run_id}:{kind}:{target}"))


def payload_hash(payload: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(payload))


def payload_uri(did: str) -> str:
    return f"db://effects/{did}"


@dataclass(frozen=True)
class EffectRow:
    id: int
    run_id: int
    incident_id: int | None
    kind: str
    delivery_id: str
    target: dict[str, Any]
    payload_hash: str | None
    permission: str
    dispatch: str
    outcome: str
    step: str | None
    attempts: int
    lookups: int
    errors: list[Any] = field(default_factory=list)
    due_at: datetime | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_record(cls, r: asyncpg.Record) -> "EffectRow":
        return cls(**{k: r[k] for k in cls.__dataclass_fields__})

    @property
    def is_final(self) -> bool:
        """Nothing more will happen without a human."""
        return (self.outcome in (Outcome.SUCCEEDED, Outcome.ACCEPTED)
                or (self.outcome == Outcome.REJECTED and self.due_at is None)
                or self.permission in (Permission.REVOKED, Permission.EXPIRED))


_COLS = ("id, run_id, incident_id, kind, delivery_id, target, payload_hash, permission, dispatch, "
         "outcome, step, attempts, lookups, errors, due_at, evidence, created_at, updated_at")

# Append one error object, keeping only the newest MAX_ERRORS_KEPT.
_APPEND_ERROR = f"""(SELECT coalesce(jsonb_agg(e ORDER BY i), '[]'::jsonb) FROM (
        SELECT e, i FROM jsonb_array_elements(effects.errors || $ERR::jsonb) WITH ORDINALITY t(e, i)
        ORDER BY i DESC LIMIT {MAX_ERRORS_KEPT}) s)"""


def _err_sql(n: int) -> str:
    return _APPEND_ERROR.replace("$ERR", f"${n}")


class Ledger:
    def __init__(self, db: Database):
        self.db = db

    # ---------- create / read ----------
    async def insert(self, *, run_id: int, kind: str, target: dict[str, Any], payload: dict[str, Any],
                     incident_id: int | None = None, stable_target: Any = None) -> tuple[EffectRow, bool]:
        """Idempotent: the same (run, kind, stable target) always maps to one row. First payload wins."""
        did = delivery_id(run_id, kind, target if stable_target is None else stable_target)
        async with self.db.transaction() as c:
            rec = await c.fetchrow(
                f"""INSERT INTO effects(run_id, incident_id, kind, delivery_id, target)
                    VALUES($1,$2,$3,$4,$5) ON CONFLICT (delivery_id) DO NOTHING RETURNING {_COLS}""",
                run_id, incident_id, kind, did, target)
            created = rec is not None
            if created:
                await c.execute("INSERT INTO blobs(uri, body) VALUES($1,$2) ON CONFLICT (uri) DO NOTHING",
                                payload_uri(did), canonical_json(payload))
            else:
                rec = await c.fetchrow(f"SELECT {_COLS} FROM effects WHERE delivery_id=$1", did)
        return EffectRow.from_record(rec), created

    async def get(self, did: str, conn: asyncpg.Connection | None = None) -> EffectRow | None:
        q = f"SELECT {_COLS} FROM effects WHERE delivery_id=$1"
        rec = await (conn.fetchrow(q, did) if conn else self.db.fetchrow(q, did))
        return EffectRow.from_record(rec) if rec else None

    async def lock(self, conn: asyncpg.Connection, did: str) -> EffectRow | None:
        rec = await conn.fetchrow(f"SELECT {_COLS} FROM effects WHERE delivery_id=$1 FOR UPDATE", did)
        return EffectRow.from_record(rec) if rec else None

    async def load_payload(self, did: str) -> dict[str, Any] | None:
        body = await self.db.load_blob(payload_uri(did))
        return json.loads(body) if body is not None else None

    # ---------- permission axis ----------
    async def set_permission(self, did: str, new: str, allowed_from: tuple[str, ...],
                             evidence: dict[str, Any] | None = None,
                             conn: asyncpg.Connection | None = None) -> EffectRow | None:
        assert new in Permission.ALL
        q = f"""UPDATE effects SET permission=$2, evidence = evidence || $4::jsonb, updated_at=clock_timestamp()
                WHERE delivery_id=$1 AND permission = ANY($3::text[]) RETURNING {_COLS}"""
        args = (did, new, list(allowed_from), evidence or {})
        rec = await (conn.fetchrow(q, *args) if conn else self.db.fetchrow(q, *args))
        return EffectRow.from_record(rec) if rec else None

    # ---------- dispatch axis ----------
    async def begin_attempt(self, conn: asyncpg.Connection, row: EffectRow, phash: str) -> EffectRow:
        """Commit-intent-before-call: written (and committed by the caller) BEFORE the provider runs."""
        rec = await conn.fetchrow(
            f"""UPDATE effects SET dispatch='started', outcome='unobserved', payload_hash=$2,
                       attempts=attempts+1, due_at=NULL, updated_at=clock_timestamp()
                WHERE id=$1 AND attempts=$3 RETURNING {_COLS}""", row.id, phash, row.attempts)
        if rec is None:
            raise RuntimeError("effect row changed under lock")   # cannot happen while FOR UPDATE is held
        return EffectRow.from_record(rec)

    async def record_step(self, row: EffectRow, step: str, evidence: dict[str, Any]) -> EffectRow | None:
        """Confirm one step of a multi-step effect (guarded on the attempt that did it)."""
        rec = await self.db.fetchrow(
            f"""UPDATE effects SET step=$3, evidence = jsonb_set(evidence, '{{steps}}',
                       coalesce(evidence->'steps', '{{}}'::jsonb) || jsonb_build_object($3::text, $4::jsonb)),
                       updated_at=clock_timestamp()
                WHERE id=$1 AND attempts=$2 AND dispatch='started' RETURNING {_COLS}""",
            row.id, row.attempts, step, evidence)
        return EffectRow.from_record(rec) if rec else None

    async def record_outcome(self, row: EffectRow, outcome: str, *, step: str | None = None,
                             evidence: dict[str, Any] | None = None, error: dict[str, Any] | None = None,
                             retry_in_s: float | None = None) -> EffectRow | None:
        """Write the result of attempt `row.attempts`. Guarded: a stale attempt cannot overwrite a newer one,
        and a definite answer from the live call may still replace an `unknown` set by a recoverer."""
        assert outcome in Outcome.ALL
        dispatch = Dispatch.STARTED if outcome == Outcome.UNKNOWN else Dispatch.COMPLETED
        rec = await self.db.fetchrow(
            f"""UPDATE effects SET outcome=$3, dispatch=$4, step=coalesce($5, step),
                       evidence = evidence || $6::jsonb,
                       errors = CASE WHEN $7::jsonb IS NULL THEN errors ELSE {_err_sql(7)} END,
                       due_at = CASE WHEN $8::float8 IS NULL THEN NULL
                                     ELSE clock_timestamp() + make_interval(secs => $8::float8) END,
                       updated_at=clock_timestamp()
                WHERE id=$1 AND attempts=$2 AND dispatch='started' AND outcome IN ('unobserved','unknown')
                RETURNING {_COLS}""",
            row.id, row.attempts, outcome, dispatch, step, evidence or {},
            [error] if error else None, retry_in_s)
        if rec is None:
            return None
        new = EffectRow.from_record(rec)
        metrics.inc("effect_outcomes", kind=new.kind, outcome=outcome)
        return new

    # ---------- reconciliation ----------
    async def mark_inflight_unknown(self, stale_s: float) -> list[EffectRow]:
        """Crash recovery: an attempt that started but never recorded an outcome is `unknown`."""
        rows = await self.db.fetch(
            f"""UPDATE effects SET outcome='unknown', updated_at=clock_timestamp(),
                       evidence = evidence || jsonb_build_object('recovered_inflight_attempt', attempts)
                WHERE dispatch='started' AND outcome='unobserved'
                  AND updated_at <= clock_timestamp() - make_interval(secs => $1::float8)
                RETURNING {_COLS}""", float(stale_s))
        out = [EffectRow.from_record(r) for r in rows]
        for r in out:
            metrics.inc("effect_outcomes", kind=r.kind, outcome=Outcome.UNKNOWN)
            metrics.inc("effect_crash_recovered", kind=r.kind)
        return out

    async def record_lookup(self, row: EffectRow, *, outcome: str | None, step: str | None = None,
                            evidence: dict[str, Any] | None = None, error: dict[str, Any] | None = None,
                            retry_in_s: float | None = None) -> EffectRow | None:
        """Result of a reconciliation lookup. `outcome=None` means still ambiguous (stays unknown).
        Guarded on the row still being the same unknown/accepted attempt."""
        if outcome is not None:
            assert outcome in (Outcome.SUCCEEDED, Outcome.REJECTED)
        rec = await self.db.fetchrow(
            f"""UPDATE effects SET lookups=lookups+1,
                       outcome=coalesce($3, outcome),
                       dispatch=CASE WHEN $3::text IS NULL THEN dispatch ELSE 'completed' END,
                       step=coalesce($4, step),
                       evidence = evidence || $5::jsonb,
                       errors = CASE WHEN $6::jsonb IS NULL THEN errors ELSE {_err_sql(6)} END,
                       due_at = CASE WHEN $7::float8 IS NULL THEN NULL
                                     ELSE clock_timestamp() + make_interval(secs => $7::float8) END,
                       updated_at=clock_timestamp()
                WHERE id=$1 AND attempts=$2 AND outcome IN ('unknown','accepted') RETURNING {_COLS}""",
            row.id, row.attempts, outcome, step, evidence or {}, [error] if error else None, retry_in_s)
        if rec is None:
            return None
        new = EffectRow.from_record(rec)
        if outcome is not None:
            metrics.inc("effect_outcomes", kind=new.kind, outcome=outcome)
        return new

    async def count_lookup(self, row: EffectRow) -> None:
        """A look-before-retry probe made by the executor (lookups are counted apart from attempts)."""
        await self.db.execute("UPDATE effects SET lookups=lookups+1 WHERE id=$1", row.id)

    async def advance_step(self, row: EffectRow, step: str, evidence: dict[str, Any]) -> EffectRow | None:
        """Reconciler found an intermediate step landed: record it without touching the outcome."""
        rec = await self.db.fetchrow(
            f"""UPDATE effects SET step=$3, evidence = jsonb_set(evidence, '{{steps}}',
                       coalesce(evidence->'steps', '{{}}'::jsonb) || jsonb_build_object($3::text, $4::jsonb)),
                       updated_at=clock_timestamp()
                WHERE id=$1 AND attempts=$2 AND outcome IN ('unknown','accepted') RETURNING {_COLS}""",
            row.id, row.attempts, step, evidence)
        return EffectRow.from_record(rec) if rec else None

    async def resolve_by_human(self, did: str, landed: bool, note: str) -> EffectRow | None:
        """Manual resolution of an unknown/final effect. landed=False re-arms one more attempt."""
        rec = await self.db.fetchrow(
            f"""UPDATE effects SET outcome=$2, dispatch='completed',
                       due_at = CASE WHEN $2 = 'rejected' THEN clock_timestamp() ELSE NULL END,
                       evidence = evidence || jsonb_build_object('human_resolution', $3::text, 'needs_human', false),
                       updated_at=clock_timestamp()
                WHERE delivery_id=$1 AND outcome IN ('unknown','rejected','accepted') RETURNING {_COLS}""",
            did, Outcome.SUCCEEDED if landed else Outcome.REJECTED, note)
        if rec is None:
            return None
        new = EffectRow.from_record(rec)
        metrics.inc("effect_outcomes", kind=new.kind, outcome=new.outcome)
        return new

    # ---------- queues ----------
    async def due_for_dispatch(self, limit: int = 50) -> list[str]:
        rows = await self.db.fetch(
            """SELECT delivery_id FROM effects
               WHERE permission='authorized'
                 AND ((dispatch='not_started' AND outcome='unobserved')
                      OR (outcome='rejected' AND due_at IS NOT NULL AND due_at <= clock_timestamp()))
               ORDER BY coalesce(due_at, created_at), id LIMIT $1""", limit)
        return [r["delivery_id"] for r in rows]

    async def needing_reconcile(self, limit: int = 50) -> list[str]:
        rows = await self.db.fetch(
            # A row flagged needs_human already used its lookups: re-probing it every pass would call Slack/GitHub
            # forever. It waits for a human resolution instead.
            """SELECT delivery_id FROM effects WHERE outcome IN ('unknown','accepted')
                  AND coalesce(evidence->>'needs_human', 'false') <> 'true'
               ORDER BY updated_at, id LIMIT $1""", limit)
        return [r["delivery_id"] for r in rows]

    async def refresh_gauges(self) -> int:
        n = await self.db.fetchval("SELECT count(*) FROM effects WHERE outcome='unknown'")
        metrics.set_gauge("effect_unknown_outstanding", float(n or 0))
        return int(n or 0)

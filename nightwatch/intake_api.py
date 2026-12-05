"""Intake controls router; the application supplies authentication and mounts this router."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, model_validator

from .intake.hygiene import validate_matcher

router = APIRouter(prefix='/api', tags=['intake'])


class SilenceInput(BaseModel):
    kind: Literal['silence', 'maintenance'] = 'silence'
    matcher: dict[str, Any]
    starts_at: datetime
    ends_at: datetime
    created_by: str | None = None
    reason: str | None = None

    @model_validator(mode='after')
    def check_values(self):
        validate_matcher(self.matcher)
        if self.starts_at.utcoffset() is None or self.ends_at.utcoffset() is None:
            raise ValueError('timestamps must include a timezone')
        if self.ends_at <= self.starts_at:
            raise ValueError('ends_at must follow starts_at')
        return self


def _worker(request: Request):
    return request.app.state.nightwatch


@router.post('/silences', status_code=201)
async def create_silence(body: SilenceInput, request: Request):
    worker = _worker(request)
    table = 'silences' if body.kind == 'silence' else 'maintenance_windows'
    row = await worker.db.fetchrow(
        f'INSERT INTO {table}(org, matcher, starts_at, ends_at, created_by, reason) '
        'VALUES($1,$2,$3,$4,$5,$6) RETURNING *', worker.settings.org, body.matcher,
        body.starts_at, body.ends_at, body.created_by, body.reason)
    return {**dict(row), 'kind': body.kind}


@router.get('/silences')
async def list_silences(request: Request):
    worker = _worker(request)
    out = []
    for table, kind in (('silences', 'silence'), ('maintenance_windows', 'maintenance')):
        rows = await worker.db.fetch(f'SELECT * FROM {table} WHERE org=$1 ORDER BY id', worker.settings.org)
        out.extend({**dict(row), 'kind': kind} for row in rows)
    return out


@router.delete('/silences/{silence_id}')
async def delete_silence(silence_id: int, request: Request, kind: Literal['silence', 'maintenance'] = 'silence'):
    worker = _worker(request)
    table = 'silences' if kind == 'silence' else 'maintenance_windows'
    row = await worker.db.fetchrow(f'DELETE FROM {table} WHERE org=$1 AND id=$2 RETURNING id', worker.settings.org, silence_id)
    if row is None:
        raise HTTPException(status_code=404, detail='Silence not found')
    return {'deleted': True}


class MaintenanceInput(SilenceInput):
    kind: Literal['maintenance'] = 'maintenance'


@router.post('/maintenance', status_code=201)
async def create_maintenance(body: MaintenanceInput, request: Request):
    return await create_silence(body, request)


@router.get('/maintenance')
async def list_maintenance(request: Request):
    worker = _worker(request)
    rows = await worker.db.fetch('SELECT * FROM maintenance_windows WHERE org=$1 ORDER BY id', worker.settings.org)
    return [{**dict(row), 'kind': 'maintenance'} for row in rows]


@router.delete('/maintenance/{window_id}')
async def delete_maintenance(window_id: int, request: Request):
    return await delete_silence(window_id, request, kind='maintenance')


@router.get('/intake/stats')
async def intake_stats(request: Request, hours: float = Query(default=24, gt=0, le=8760)):
    worker = _worker(request)
    rows = await worker.db.fetch('''SELECT correlation, incident_id FROM alerts
        WHERE org=$1 AND received_at >= clock_timestamp() - $2::float8 * interval '1 hour' ''',
        worker.settings.org, hours)
    reasons: dict[str, int] = {}
    merged = new = 0
    for row in rows:
        correlation = row['correlation'] or {}
        reason = correlation.get('suppressed')
        if reason:
            category = reason.split(':', 1)[0]
            reasons[category] = reasons.get(category, 0) + 1
        elif row['incident_id'] is not None:
            if correlation.get('decision') == 'merge' and not correlation.get('shadow'):
                merged += 1
            else:
                new += 1
    # Duplicate notifications are not persisted by the existing intake path; their counts
    # and a time-windowed ratio cannot be recovered reliably from alert rows.
    return {'ingested': len(rows), 'full_duplicates': None, 'partial_duplicates': None,
            'suppressed_by_reason': reasons, 'merged': merged, 'new_incidents': new, 'dedup_ratio': None}

"""Read and operator endpoints for the web console. The application mounts this router behind its API-key
middleware. Every read here is a plain SELECT; the only writes are operator answers (feedback, effect authorize /
revoke / resolve), and effect transitions go through EffectExecutor so the ledger's guarded state machine decides."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool, field_validator

from .admission.budget import SEVERITY_RANK_SQL, budget_usage
from .memory import apply_feedback
from .models import REASON_TEXT
from .safety import redact, redact_obj

router = APIRouter(prefix='/api', tags=['console'])

# Repository directory the proof files are read from (fixed relative names only; tests point it elsewhere).
REPO_DIR = Path(__file__).resolve().parent.parent
MAX_RESULT_FILE = 5_000_000
RECORD_EXCERPT_CHARS = 2000
INCIDENT_STATUSES = ('new', 'queued', 'dispatched', 'running', 'investigated', 'unfinished', 'merged', 'abandoned')
EFFECT_STATES = ('needs_human', 'pending_approval', 'in_flight', 'done', 'all')

# Same ordering as the drain's _NEXT_QUEUED (per org), so position 1 is the incident the drain starts next.
_QUEUE_ORDER = f"{SEVERITY_RANK_SQL}, (start_attempts > 0), coalesce(queued_at, opened_at), id"
_QUEUE_POSITIONS = (f"SELECT id, row_number() OVER (PARTITION BY org ORDER BY {_QUEUE_ORDER}) AS position "
                    "FROM incidents WHERE status='queued'")
_NEEDS_HUMAN = "(e.outcome='unknown' OR coalesce(e.evidence->>'needs_human', 'false')='true')"
_EFFECT_STATE_SQL = {
    'needs_human': _NEEDS_HUMAN,
    'pending_approval': "e.permission='pending'",
    'in_flight': f"e.dispatch='started' AND e.outcome IN ('unobserved','accepted','unknown') AND NOT {_NEEDS_HUMAN}",
    # A final rejection that asks for a human is listed under needs_human, not here.
    'done': f"(e.outcome='succeeded' OR (e.outcome='rejected' AND e.due_at IS NULL)) AND NOT {_NEEDS_HUMAN}",
    'all': 'true',
}
_EFFECT_SELECT = f"SELECT e.*, i.title AS incident_title, {_NEEDS_HUMAN} AS needs_human FROM effects e LEFT JOIN incidents i ON i.id=e.incident_id"


def _worker(request: Request):
    return request.app.state.nightwatch


def _effect_out(row) -> dict[str, Any]:
    d = dict(row)
    for k in ('target', 'evidence', 'errors'):
        if k in d:
            d[k] = redact_obj(d[k])
    return d


def _compact_effect(row) -> dict[str, Any]:
    return {k: row[k] for k in ('delivery_id', 'kind', 'permission', 'dispatch', 'outcome')}


def _run_out(row) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in ('id', 'status', 'started_at', 'heartbeat_at', 'stop_reason', 'kind')}


async def _latest_runs(db, incident_ids: list[int]) -> dict[int, Any]:
    rows = await db.fetch('SELECT DISTINCT ON (incident_id) id, incident_id, status, started_at, heartbeat_at, stop_reason, kind '
                          'FROM runs WHERE incident_id = ANY($1::bigint[]) ORDER BY incident_id, id DESC', incident_ids)
    return {r['incident_id']: r for r in rows}


async def _suppressed_for(db, incident_ids: list[int]) -> dict[int, str]:
    rows = await db.fetch("SELECT DISTINCT ON (incident_id) incident_id, correlation->>'suppressed' AS s FROM alerts "
                          "WHERE incident_id = ANY($1::bigint[]) AND correlation ? 'suppressed' ORDER BY incident_id, id",
                          incident_ids)
    return {r['incident_id']: r['s'] for r in rows if r['s']}


async def _rule_reasons(db, refs: list[str]) -> dict[str, dict[str, Any]]:
    """'silence:3' / 'maintenance:7' -> {"rule", "id", "reason"} (reason from the rule row, '' if it is gone)."""
    out: dict[str, dict[str, Any]] = {}
    wanted: dict[str, list[int]] = {'silence': [], 'maintenance': []}
    for ref in refs:
        kind, _, num = (ref or '').partition(':')
        if kind in wanted and num.isdigit():
            wanted[kind].append(int(num))
            out[ref] = {'rule': kind, 'id': int(num), 'reason': ''}
    for kind, table in (('silence', 'silences'), ('maintenance', 'maintenance_windows')):
        if wanted[kind]:
            for r in await db.fetch(f'SELECT id, reason FROM {table} WHERE id = ANY($1::bigint[])', wanted[kind]):
                out[f'{kind}:{r["id"]}']['reason'] = r['reason'] or ''
    return out


# ---------------------------------------------------------------------------------------------- server time
@router.get('/server-time')
async def server_time(request: Request):
    w = _worker(request)
    s = w.settings
    now = await w.db.fetchval('SELECT clock_timestamp()')
    label = ('scripted demo model' if s.scripted else
             (f'model router ({s.models_config})' if s.models_config else f'{s.llm_provider} {s.model_investigator}'))
    return {'now': now, 'heartbeat_s': s.heartbeat_s, 'sweep_dead_after_s': s.sweep_dead_after_s,
            'mode': 'scripted' if s.scripted else 'live', 'mode_label': label,
            'window_seconds': s.window_seconds, 'max_per_window': s.max_per_window,
            'max_concurrent': s.max_concurrent, 'max_per_hour': s.max_per_hour}


# ---------------------------------------------------------------------------------------------- incidents
@router.get('/incidents')
async def incidents(request: Request, status: str | None = None, limit: int = 200, before_id: int | None = None):
    if limit < 1 or limit > 1000:
        raise HTTPException(400, 'limit must be between 1 and 1000')
    if status is not None and status not in INCIDENT_STATUSES:
        raise HTTPException(400, f'status must be one of {", ".join(INCIDENT_STATUSES)}')
    db = _worker(request).db
    rows = await db.fetch(
        f"SELECT i.id, i.status, i.severity, i.service, i.title, i.alert_count, i.queue_reason, i.unfinished_reason, "
        f"i.opened_at, i.last_alert_at, i.summary, i.report->>'confidence' AS confidence, i.continuation_count, "
        f"q.position AS queue_position FROM incidents i LEFT JOIN ({_QUEUE_POSITIONS}) q ON q.id=i.id "
        "WHERE ($2::bigint IS NULL OR i.id < $2) AND ($3::text IS NULL OR i.status = $3) ORDER BY i.id DESC LIMIT $1",
        limit, before_id, status)
    ids = [r['id'] for r in rows]
    runs = await _latest_runs(db, ids)
    findings: dict[int, list] = {}
    run_ids = [r['id'] for r in runs.values()]
    for f in await db.fetch('SELECT run_id, agent_id, role, status, strength FROM findings WHERE run_id = ANY($1::bigint[]) ORDER BY id', run_ids):
        findings.setdefault(f['run_id'], []).append({k: f[k] for k in ('agent_id', 'role', 'status', 'strength')})
    effects: dict[int, list] = {}
    for e in await db.fetch('SELECT incident_id, delivery_id, kind, permission, dispatch, outcome FROM effects '
                            'WHERE incident_id = ANY($1::bigint[]) ORDER BY id', ids):
        effects.setdefault(e['incident_id'], []).append(_compact_effect(e))
    suppressed = await _suppressed_for(db, ids)
    rules = await _rule_reasons(db, list(suppressed.values()))
    out = []
    for r in rows:
        run = runs.get(r['id'])
        out.append({**dict(r), 'reason_text': REASON_TEXT.get(r['queue_reason']),
                    'suppressed': rules.get(suppressed.get(r['id'], '')),
                    'run': _run_out(run), 'rounds': findings.get(run['id'], []) if run else [],
                    'effects': effects.get(r['id'], [])})
    return out


def _tool_history(finding, calls: dict[tuple, list], used: dict[tuple, int]) -> list[dict[str, Any]]:
    """Map a finding's stored tool history to the console shape. Timestamps come from the matching tool_calls row
    (same run, agent and tool, in call order); a call that never reached the gateway has none, so they are omitted."""
    out = []
    for h in finding['tool_history'] or []:
        if not isinstance(h, dict) or not h.get('tool'):
            continue
        key = (finding['run_id'], finding['agent_id'], h['tool'])
        n = used.get(key, 0)
        used[key] = n + 1
        status = h.get('status')
        item: dict[str, Any] = {'tool': h['tool'], 'is_error': status == 'error', 'cached': bool(h.get('cached')),
                                'refused': status == 'refused',
                                'loop_guard': h.get('guard') if h.get('guard') in ('soft', 'hard') else None}
        matches = calls.get(key, [])
        if n < len(matches):
            c = matches[n]
            item.update(started_at=c['started_at'], ended_at=c['ended_at'])
            item['is_error'] = item['is_error'] or bool(c['is_error'])
        out.append(item)
    return out


@router.get('/incidents/{incident_id}')
async def incident(incident_id: int, request: Request, events_after: int = 0):
    db = _worker(request).db
    row = await db.fetchrow('SELECT * FROM incidents WHERE id=$1', incident_id)
    if not row:
        raise HTTPException(404, 'incident not found')
    report = row['report'] or {}
    position = await db.fetchval(f'SELECT position FROM ({_QUEUE_POSITIONS}) q WHERE id=$1', incident_id)
    events = await db.fetch('SELECT e.* FROM run_events e JOIN runs r ON r.id=e.run_id WHERE r.incident_id=$1 AND e.id > $2 '
                            'ORDER BY e.id LIMIT 1000', incident_id, events_after)
    findings = await db.fetch('SELECT f.* FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1 ORDER BY f.id', incident_id)
    calls: dict[tuple, list] = {}
    for c in await db.fetch('SELECT c.run_id, c.agent_id, c.tool, c.started_at, c.ended_at, c.is_error FROM tool_calls c '
                            'JOIN runs r ON r.id=c.run_id WHERE r.incident_id=$1 ORDER BY c.id', incident_id):
        calls.setdefault((c['run_id'], c['agent_id'], c['tool']), []).append(c)
    used: dict[tuple, int] = {}
    effects = await db.fetch(f'{_EFFECT_SELECT} WHERE e.incident_id=$1 ORDER BY e.id', incident_id)
    run = (await _latest_runs(db, [incident_id])).get(incident_id)
    return {
        'incident': {**dict(row), 'confidence': report.get('confidence'), 'queue_position': position,
                     'reason_text': REASON_TEXT.get(row['queue_reason'])},
        'report_markdown': report.get('markdown'), 'confidence': report.get('confidence'), 'report': row['report'],
        'findings': [{'agent_id': f['agent_id'], 'role': f['role'], 'wave': f['wave'], 'status': f['status'],
                      'strength': f['strength'], 'citations': f['citations'], 'error_message': f['error_message'],
                      'tool_history': _tool_history(f, calls, used)} for f in findings],
        'run': _run_out(run),
        'effects': [_effect_out(e) for e in effects],
        'events': [{**dict(e), 'payload': redact_obj(e['payload'])} for e in events],
    }


@router.get('/incidents/{incident_id}/events')
async def incident_events(incident_id: int, request: Request, after: int = 0, limit: int = 200):
    if limit < 1 or limit > 1000:
        raise HTTPException(400, 'limit must be between 1 and 1000')
    db = _worker(request).db
    if not await db.fetchval('SELECT EXISTS(SELECT 1 FROM incidents WHERE id=$1)', incident_id):
        raise HTTPException(404, 'incident not found')
    rows = await db.fetch('SELECT e.id, e.ts, e.kind, e.payload FROM run_events e JOIN runs r ON r.id=e.run_id '
                          'WHERE r.incident_id=$1 AND e.id > $2 ORDER BY e.id LIMIT $3', incident_id, after, limit)
    return {'events': [{**dict(r), 'payload': redact_obj(r['payload'])} for r in rows],
            'last_id': rows[-1]['id'] if rows else after}


def _record_excerpt(text: str, record_id: str) -> str | None:
    """The record object carrying this id (`"id"` key, as investigators collect them), or None. A truncated
    excerpt that no longer parses is searched for the id key textually instead."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        pattern = re.compile(r'"id"\s*:\s*"?' + re.escape(record_id) + r'(?![\w.:-])')
        m = pattern.search(text)
        if not m:
            return None
        start = max(0, text.rfind('{', 0, m.start()))
        return text[start:start + RECORD_EXCERPT_CHARS]
    stack = [data]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            v = x.get('id')
            if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) == record_id:
                return json.dumps(x, ensure_ascii=False, default=str)
            stack.extend(v for v in x.values() if isinstance(v, (dict, list)))
        elif isinstance(x, list):
            stack.extend(i for i in x if isinstance(i, (dict, list)))
    return None


@router.get('/incidents/{incident_id}/records/{record_id}')
async def incident_record(incident_id: int, record_id: str, request: Request):
    if not record_id or len(record_id) > 256:
        raise HTTPException(404, 'record not found')
    db = _worker(request).db
    rows = await db.fetch(
        'SELECT c.tool, c.output_excerpt FROM tool_calls c JOIN runs r ON r.id=c.run_id '
        'WHERE r.incident_id=$1 AND c.output_excerpt IS NOT NULL AND strpos(c.output_excerpt, $2) > 0 ORDER BY c.id',
        incident_id, record_id)
    for r in rows:
        excerpt = _record_excerpt(r['output_excerpt'], record_id)
        if excerpt is not None:
            return {'record_id': record_id, 'excerpt': redact(excerpt)[:RECORD_EXCERPT_CHARS],
                    'source': f"tool_call:{r['tool']}"}
    raise HTTPException(404, 'record not found')


class FeedbackInput(BaseModel):
    kind: Literal['wrong_root_cause', 'acknowledge']
    note: str | None = Field(default=None, max_length=2000)


@router.post('/incidents/{incident_id}/feedback')
async def incident_feedback(incident_id: int, body: FeedbackInput, request: Request):
    db = _worker(request).db
    if not await db.fetchval('SELECT EXISTS(SELECT 1 FROM incidents WHERE id=$1)', incident_id):
        raise HTTPException(404, 'incident not found')
    value = redact(body.note) if body.note and body.note.strip() else body.kind
    recorded = await db.fetchval('INSERT INTO incident_feedback(incident_id, kind, user_id, value) VALUES($1,$2,$3,$4) '
                                 'ON CONFLICT (incident_id, kind, user_id) DO NOTHING RETURNING id',
                                 incident_id, body.kind, 'api', value)
    if recorded is not None:
        await apply_feedback(db, incident_id, body.kind)   # only a first answer moves memory trust
    return {'recorded': recorded is not None}


@router.get('/suppressed')
async def suppressed(request: Request, limit: int = 200):
    if limit < 1 or limit > 1000:
        raise HTTPException(400, 'limit must be between 1 and 1000')
    w = _worker(request)
    rows = await w.db.fetch("SELECT id, received_at, title, service, correlation->>'suppressed' AS ref FROM alerts "
                            "WHERE org=$1 AND correlation ? 'suppressed' ORDER BY id DESC LIMIT $2", w.settings.org, limit)
    rules = await _rule_reasons(w.db, [r['ref'] for r in rows])
    out = []
    for r in rows:
        rule = rules.get(r['ref']) or {'rule': (r['ref'] or '').partition(':')[0], 'id': None, 'reason': ''}
        out.append({'alert_id': r['id'], 'received_at': r['received_at'], 'title': r['title'], 'service': r['service'],
                    **rule})
    return out


# ---------------------------------------------------------------------------------------------- effects
@router.get('/effects')
async def effects(request: Request, state: str = 'all', limit: int = 200):
    if state not in EFFECT_STATES:
        raise HTTPException(400, f'state must be one of {", ".join(EFFECT_STATES)}')
    if limit < 1 or limit > 1000:
        raise HTTPException(400, 'limit must be between 1 and 1000')
    rows = await _worker(request).db.fetch(f'{_EFFECT_SELECT} WHERE {_EFFECT_STATE_SQL[state]} ORDER BY e.id DESC LIMIT $1', limit)
    return {'effects': [_effect_out(r) for r in rows]}


async def _effect_row(db, delivery_id: str):
    return await db.fetchrow(f'{_EFFECT_SELECT} WHERE e.delivery_id=$1', delivery_id)


async def _transition(request: Request, delivery_id: str, action) -> dict[str, Any]:
    if len(delivery_id) > 64:
        raise HTTPException(404, 'effect not found')
    w = _worker(request)
    before = await _effect_row(w.db, delivery_id)
    if before is None:
        raise HTTPException(404, 'effect not found')
    if await action(w.effects) is None:
        raise HTTPException(409, f"not allowed from permission={before['permission']} outcome={before['outcome']}")
    return _effect_out(await _effect_row(w.db, delivery_id))


class AuthorizeInput(BaseModel):
    by: str | None = Field(default=None, max_length=200)


class RevokeInput(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator('reason')
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError('reason is required')
        return v.strip()


class ResolveInput(BaseModel):
    landed: StrictBool
    note: str = Field(max_length=2000)

    @field_validator('note')
    @classmethod
    def long_enough(cls, v: str) -> str:
        if len(v.strip()) < 5:
            raise ValueError('note must be at least 5 characters')
        return v.strip()


@router.post('/effects/{delivery_id}/authorize')
async def authorize_effect(delivery_id: str, request: Request, body: AuthorizeInput | None = None):
    by = (body.by.strip() if body and body.by and body.by.strip() else 'api')
    return await _transition(request, delivery_id, lambda ex: ex.authorize(delivery_id, redact(by)))


@router.post('/effects/{delivery_id}/revoke')
async def revoke_effect(delivery_id: str, body: RevokeInput, request: Request):
    return await _transition(request, delivery_id, lambda ex: ex.revoke(delivery_id, 'api', redact(body.reason)))


@router.post('/effects/{delivery_id}/resolve')
async def resolve_effect(delivery_id: str, body: ResolveInput, request: Request):
    return await _transition(request, delivery_id, lambda ex: ex.resolve(delivery_id, body.landed, redact(body.note)))


# ---------------------------------------------------------------------------------------------- queue
@router.get('/queue')
async def queue(request: Request, org: str | None = Query(default=None, max_length=200)):
    w = _worker(request)
    org = org or w.settings.org
    rows = await w.db.fetch(
        f"SELECT i.id AS incident_id, i.title, i.severity, i.queue_reason, q.position, i.queued_at FROM incidents i "
        f"JOIN ({_QUEUE_POSITIONS}) q ON q.id=i.id WHERE i.org=$1 ORDER BY q.position", org)
    async with w.db.pool.acquire() as conn:
        budget = await budget_usage(conn, w.settings, org)
    return {'queued': [{**dict(r), 'reason_text': REASON_TEXT.get(r['queue_reason'])} for r in rows], 'budget': budget}


# ---------------------------------------------------------------------------------------------- proof files
def _read_repo_file(rel: str) -> str | None:
    """Read one fixed, repo-relative file. Refuses anything that resolves outside the repo (a symlinked file)
    and anything larger than MAX_RESULT_FILE."""
    root = REPO_DIR.resolve()
    try:
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > MAX_RESULT_FILE:
            return None
        return path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _json_file(rel: str) -> Any:
    text = _read_repo_file(rel)
    if text is None:
        return None
    try:
        return redact_obj(json.loads(text))
    except ValueError:
        return None


def _snake(header: str) -> str:
    return re.sub(r'[^a-z0-9]+', '_', header.strip().lower()).strip('_')


def _markdown_table(text: str | None) -> list[dict[str, str]] | None:
    """Rows of the first markdown table in the text, keyed by snake_case header."""
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines()]
    for i in range(len(lines) - 1):
        if lines[i].startswith('|') and re.fullmatch(r'\|[\s:|-]+\|', lines[i + 1] or ''):
            headers = [_snake(h) for h in lines[i].strip('|').split('|')]
            rows = []
            for ln in lines[i + 2:]:
                if not ln.startswith('|'):
                    break
                cells = [c.strip() for c in ln.strip('|').split('|')]
                rows.append(redact_obj(dict(zip(headers, cells))))
            return rows
    return None


@router.get('/lab/results')
async def lab_results():
    return {'scripted': {'direct': _json_file('lab/baseline.scripted.json'),
                         'wire': _json_file('lab/baseline.scripted.wire.json')},
            'real': _json_file('lab/results.json'),
            'chaos': _markdown_table(_read_repo_file('chaos/RESULTS.md')),
            'soak': _json_file('soak/RESULTS.json')}

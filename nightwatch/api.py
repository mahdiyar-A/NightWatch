"""HTTP interface for the NightWatch console and alert sources."""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from .intake.webhooks import explode
from .telemetry import configure as configure_telemetry
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse

from . import metrics
from .config import Settings
from .db import Database
from .lab import load_all, load_scenario
from .intake import ingest_alert
from .liveness import ContinuationRefused
from .models import REASON_TEXT
from .orchestrator import NightWatch


@asynccontextmanager
async def lifespan(app):
    settings = Settings.from_env()
    configure_telemetry()      # no-op unless OTEL_EXPORTER_OTLP_ENDPOINT / NIGHTWATCH_OTEL_CONSOLE is set
    if not settings.database_url:
        from .devdb import ensure_dev_postgres
        url = ensure_dev_postgres()
    else:
        url = settings.database_url
    db = await Database.connect(url)
    await db.migrate()
    app.state.nightwatch = NightWatch(db, settings)
    await app.state.nightwatch.start()
    try:
        yield
    finally:
        await app.state.nightwatch.stop()
        await db.close()


from .slack_app import router as slack_router
app = FastAPI(lifespan=lifespan)
app.include_router(slack_router)   # signed Slack events/interactions; returns 503 unless SLACK_SIGNING_SECRET is set


def nw(request: Request):
    return request.app.state.nightwatch


@app.get('/healthz')
async def healthz():
    return {'status': 'ok'}


@app.get('/metrics', response_class=PlainTextResponse)
async def prometheus():
    return metrics.render()


@app.post('/alerts/{source}')
async def alerts(source: str, request: Request):
    try:
        raw = await request.json()
    except ValueError:
        raise HTTPException(400, 'body must be valid JSON')
    if not isinstance(raw, dict):
        raise HTTPException(422, 'body must be a JSON object')
    if len(source) > 64:
        raise HTTPException(422, 'source too long')
    alerts = explode(source, raw)           # one webhook can carry many alerts, or only a resolution
    if not alerts:
        return {'ignored': True, 'alerts': 0}
    results = [asdict(await nw(request).ingest(source, a)) for a in alerts]
    return results[0] if len(results) == 1 else {'alerts': len(results), 'results': results}


@app.get('/api/info')
async def info(request: Request):
    s = nw(request).settings
    return {'mode_label': 'scripted demo model' if s.scripted else (f'model router ({s.models_config})' if s.models_config else f'{s.llm_provider} {s.model_investigator}')}


@app.get('/api/models')
async def models(request: Request):
    llm = nw(request)._llm
    return llm.status() if hasattr(llm, 'status') else []


@app.get('/api/scenarios')
async def scenarios(request: Request):
    return [s.name for s in load_all(nw(request).settings.fixtures_dir)]


@app.post('/api/replay/{scenario}')
async def replay(scenario: str, request: Request):
    if Path(scenario).name != scenario:
        raise HTTPException(404, 'scenario not found')
    try:
        sc = load_scenario(nw(request).settings.fixtures_dir, scenario)
    except (ValueError, OSError):
        raise HTTPException(404, 'scenario not found')
    raw = dict(sc.alert)
    raw['scenario'] = scenario
    raw['source_alert_id'] = f"{raw.get('source_alert_id', scenario)}-{uuid.uuid4()}"
    result = await nw(request).ingest(raw.get('source', 'replay'), raw)
    status = await nw(request).db.fetchval('SELECT status FROM incidents WHERE id=$1', result.incident_id)
    return {'incident_id': result.incident_id, 'status': status}


@app.post('/api/flood')
async def flood(request: Request, n: int = 40):
    if n < 1 or n > 1000:
        raise HTTPException(400, 'n must be between 1 and 1000')
    token = uuid.uuid4().hex
    duplicates = 0
    for i in range(n):
        key = i if i % 5 else max(0, i - 1)
        raw = {'source_alert_id': f'{token}-{key}', 'title': 'service outage' if key < n // 2 else f'alert {key}', 'service': 'outage' if key < n // 2 else f'service-{key}', 'severity': 'high'}
        worker = nw(request)
        result = await ingest_alert(worker.db, worker.settings.replace(corr_mode='live'), 'flood', raw, start_run=worker.start_run)
        duplicates += int(result.duplicate)
    return {'sent': n, 'duplicates': duplicates}


@app.get('/api/incidents')
async def incidents(request: Request):
    rows = await nw(request).db.fetch('SELECT id,status,severity,service,title,alert_count,queue_reason,unfinished_reason FROM incidents ORDER BY id DESC')
    return [{**dict(r), 'reason_text': REASON_TEXT.get(r['queue_reason'])} for r in rows]


@app.get('/api/incidents/{incident_id}')
async def incident(incident_id: int, request: Request):
    db = nw(request).db
    row = await db.fetchrow('SELECT * FROM incidents WHERE id=$1', incident_id)
    if not row:
        raise HTTPException(404, 'incident not found')
    report = row['report'] or {}
    events = await db.fetch('SELECT e.* FROM run_events e JOIN runs r ON r.id=e.run_id WHERE r.incident_id=$1 ORDER BY e.id', incident_id)
    findings = await db.fetch('SELECT f.* FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1 ORDER BY f.id', incident_id)
    effects = await db.fetch('SELECT * FROM effects WHERE incident_id=$1 ORDER BY id', incident_id)
    return {'incident': {**dict(row), 'confidence': report.get('confidence')}, 'report_markdown': report.get('markdown'), 'confidence': report.get('confidence'), 'events': [dict(r) for r in events], 'findings': [dict(r) for r in findings], 'effects': [dict(r) for r in effects]}


@app.post('/api/incidents/{incident_id}/continue')
async def continue_incident(incident_id: int, request: Request):
    try:
        result = await nw(request).continue_incident(incident_id)
    except ContinuationRefused as exc:
        raise HTTPException(409, exc.reason)
    return {'incident_id': incident_id, 'continuation_no': result.continuation_no}


@app.post('/api/incidents/{incident_id}/demo-effect')
async def demo_effect(incident_id: int, request: Request, fault: str | None = None):
    if fault not in (None, 'drop_response'):
        raise HTTPException(400, 'unknown fault')
    try:
        effect = await nw(request).demo_effect(incident_id, fault)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    return asdict(effect)


@app.get('/api/fake-slack')
async def fake_slack(request: Request):
    return [dict(m, channel=channel) for channel, messages in nw(request).slack.messages.items() for m in messages]


@app.get('/')
async def index():
    return FileResponse(Path(__file__).parent / 'web' / 'index.html')

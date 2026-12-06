"""HTTP interface for the NightWatch console and alert sources."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from .intake.webhooks import explode
from .telemetry import configure as configure_telemetry
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import metrics
from .config import Settings, request_budget_s, serverless
from .db import Database
from .lab import load_all, load_scenario
from .intake import ingest_alert
from .liveness import ContinuationRefused
from .orchestrator import NightWatch, track_runs, wait_runs

WEB_DIR = Path(__file__).parent / 'web'


async def _boot(app) -> NightWatch:
    settings = Settings.from_env()
    configure_telemetry()      # no-op unless OTEL_EXPORTER_OTLP_ENDPOINT / NIGHTWATCH_OTEL_CONSOLE is set
    if settings.database_url:
        url = settings.database_url
    elif serverless():
        raise RuntimeError('DATABASE_URL is required in serverless mode (no local Postgres can be started)')
    else:
        from .devdb import ensure_dev_postgres
        url = ensure_dev_postgres()
    db = await Database.connect(url)
    await db.migrate()
    app.state.nightwatch = NightWatch(db, settings)
    return app.state.nightwatch


_boot_lock = asyncio.Lock()


async def _ensure_worker(app) -> NightWatch:
    """Serverless platforms that skip the ASGI lifespan still get a worker: built on the first request."""
    worker = getattr(app.state, 'nightwatch', None)
    if worker is None:
        async with _boot_lock:
            worker = getattr(app.state, 'nightwatch', None) or await _boot(app)
    return worker


@asynccontextmanager
async def lifespan(app):
    worker = await _boot(app)
    # Serverless (NIGHTWATCH_SERVERLESS=1): an invocation is frozen or ends between requests, so no background
    # loop (drain, sweeper, effects) would run reliably. Each request finishes the work it starts and cron calls
    # /api/tick for the rest. Runs still heart-beat on their own thread while their request is alive.
    if not serverless():
        await worker.start()
    try:
        yield
    finally:
        await worker.stop()
        await worker.db.close()


from .slack_app import router as slack_router
app = FastAPI(lifespan=lifespan)
app.include_router(slack_router)   # signed Slack events/interactions; returns 503 unless SLACK_SIGNING_SECRET is set
from .intake_api import router as intake_router
app.include_router(intake_router)  # silences and intake statistics (behind the same API key as every other route)
from .console_api import router as console_router
app.include_router(console_router)  # console reads and operator answers (same API key)

FLOOD_ORG = 'demo-flood'
MAX_ALERT_BODY = 1_000_000         # bytes accepted on /alerts/{source}
MAX_ALERTS_PER_WEBHOOK = 200        # one batch may not ingest an unbounded number of alerts inside one request
# Routes that need no API key: liveness probe, the static console files (no data in them; every datum comes from
# the keyed /api routes), and Slack routes, which authenticate every request with the Slack signing secret instead.
_OPEN_PATHS = ('/healthz', '/', '/ui', '/favicon.svg', '/favicon.png', '/favicon.ico')
_OPEN_PREFIXES = ('/slack/', '/ui/', '/css/', '/js/')
# Endpoints that start investigations or outward effects (model cost, Slack posts): rate-limited per client.
# Authorizing an effect or answering "it did not land" (which re-arms a write) also leads to an outward post.
_EXPENSIVE = (re.compile(r'^/api/flood$'), re.compile(r'^/api/replay/'), re.compile(r'^/api/incidents/\d+/continue$'),
              re.compile(r'^/api/incidents/\d+/demo-effect$'), re.compile(r'^/api/effects/[^/]+/(authorize|resolve)$'))


def nw(request: Request):
    return request.app.state.nightwatch


def effects_live() -> bool:
    """Outward effects reach real systems (or are granted without a human)."""
    return bool(os.getenv('SLACK_BOT_TOKEN')) or os.getenv('EFFECTS_AUTO_AUTHORIZE') == '1'


def auth_required(settings) -> bool:
    """A key is mandatory whenever a real model (cost) or live effects are configured. Only the scripted demo with no
    live effects may run open, and then only if no key was set at all."""
    return bool(os.getenv('NIGHTWATCH_API_KEY')) or not settings.scripted or effects_live()


def _presented(request: Request) -> str | None:
    auth = request.headers.get('authorization', '')
    if auth[:7].lower() == 'bearer ':
        return auth[7:].strip()
    return request.headers.get('x-api-key')


def _matches(presented: str | None, *secrets: str | None) -> bool:
    if not presented:
        return False
    ok = False
    for secret in secrets:
        if secret:   # compare against every configured secret (constant time each), no early exit
            ok |= hmac.compare_digest(presented.encode(), secret.encode())
    return ok


class RateLimiter:
    """Small in-process sliding-window limiter (per client and endpoint group). Per process only: it bounds abuse of
    an open demo, it is not a distributed quota (the admission budgets in Postgres are the real cost cap)."""

    def __init__(self, limit: int, window_s: float = 60.0):
        self.limit, self.window_s = limit, window_s
        self.hits: dict[tuple[str, str], deque] = {}

    def allow(self, key: tuple[str, str]) -> bool:
        now = time.monotonic()
        q = self.hits.setdefault(key, deque())
        while q and now - q[0] > self.window_s:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        if len(self.hits) > 10_000:       # bound memory under many client addresses
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] <= self.window_s}
        return True


def _limiter(request: Request) -> RateLimiter:
    worker = nw(request)
    lim = getattr(worker, '_api_limiter', None)
    if lim is None:
        lim = worker._api_limiter = RateLimiter(int(os.getenv('NIGHTWATCH_RATE_LIMIT_PER_MIN', '20')))
    return lim


@app.middleware('http')
async def authenticate(request: Request, call_next):
    path = request.url.path
    request.state.started = time.monotonic()      # the serverless request budget counts from here
    if path in _OPEN_PATHS or path.startswith(_OPEN_PREFIXES):
        return await call_next(request)
    settings = (await _ensure_worker(request.app)).settings
    key = os.getenv('NIGHTWATCH_API_KEY')
    webhook = os.getenv('WEBHOOK_TOKEN') if path.startswith('/alerts/') else None
    # A scheduler sends `Authorization: Bearer $CRON_SECRET`; that secret opens /api/tick and nothing else.
    cron = os.getenv('CRON_SECRET') if path == '/api/tick' else None
    if auth_required(settings) or webhook or cron:
        if not key and not webhook and not cron:
            # Fail closed: a real model or live effects with no key configured would leave cost and Slack open.
            return JSONResponse({'detail': 'API key required: set NIGHTWATCH_API_KEY'}, status_code=401,
                                headers={'WWW-Authenticate': 'Bearer'})
        if not _matches(_presented(request), key, webhook, cron):
            return JSONResponse({'detail': 'invalid or missing API key'}, status_code=401,
                                headers={'WWW-Authenticate': 'Bearer'})
    if request.method == 'POST':
        for i, pattern in enumerate(_EXPENSIVE):
            if pattern.match(path):
                client = request.client.host if request.client else 'unknown'
                if not _limiter(request).allow((client, str(i))):
                    return JSONResponse({'detail': 'rate limited'}, status_code=429, headers={'Retry-After': '60'})
                break
    return await call_next(request)


async def _bounded_body(request: Request, cap: int) -> bytes:
    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > cap:
        raise HTTPException(413, f'body larger than {cap} bytes')
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > cap:
            raise HTTPException(413, f'body larger than {cap} bytes')
    return bytes(body)


def _deadline(request: Request) -> float:
    return getattr(request.state, 'started', time.monotonic()) + request_budget_s()


@asynccontextmanager
async def finish_inline(request: Request):
    """Serverless mode: keep this invocation alive until the runs started inside the block finish (or the request
    budget runs out), so an investigation completes inside the request that started it. A no-op otherwise."""
    if not serverless():
        yield
        return
    with track_runs() as started:
        yield
    await wait_runs(started, _deadline(request))


@app.get('/healthz')
async def healthz():
    return {'status': 'ok'}


@app.get('/metrics', response_class=PlainTextResponse)
async def prometheus():
    return metrics.render()


@app.post('/alerts/{source}')
async def alerts(source: str, request: Request):
    if len(source) > 64:
        raise HTTPException(422, 'source too long')
    body = await _bounded_body(request, MAX_ALERT_BODY)
    try:
        raw = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, 'body must be valid JSON')
    if not isinstance(raw, dict):
        raise HTTPException(422, 'body must be a JSON object')
    alerts = explode(source, raw)           # one webhook can carry many alerts, or only a resolution
    if not alerts:
        return {'ignored': True, 'alerts': 0}
    if len(alerts) > MAX_ALERTS_PER_WEBHOOK:
        raise HTTPException(413, f'at most {MAX_ALERTS_PER_WEBHOOK} alerts per webhook')
    async with finish_inline(request):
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
    async with finish_inline(request):
        result = await nw(request).ingest(raw.get('source', 'replay'), raw)
    status = await nw(request).db.fetchval('SELECT status FROM incidents WHERE id=$1', result.incident_id)
    return {'incident_id': result.incident_id, 'status': status}


@app.post('/api/flood')
async def flood(request: Request, n: int = 40):
    worker = nw(request)
    if not worker.settings.scripted:
        raise HTTPException(404, 'flood is a demo endpoint (scripted model only)')
    if n < 1 or n > 1000:
        raise HTTPException(400, 'n must be between 1 and 1000')
    token = uuid.uuid4().hex
    duplicates = 0
    # The flood runs in its own org: it shows queueing against that org's budgets without consuming the budget that
    # genuine alerts of the real org need.
    flood_settings = worker.settings.replace(corr_mode='live', org=FLOOD_ORG)
    async with finish_inline(request):
        for i in range(n):
            key = i if i % 5 else max(0, i - 1)
            raw = {'source_alert_id': f'{token}-{key}', 'title': 'service outage' if key < n // 2 else f'alert {key}', 'service': 'outage' if key < n // 2 else f'service-{key}', 'severity': 'high'}
            result = await ingest_alert(worker.db, flood_settings, 'flood', raw, start_run=worker.start_run)
            duplicates += int(result.duplicate)
    return {'sent': n, 'duplicates': duplicates}


@app.post('/api/incidents/{incident_id}/continue')
async def continue_incident(incident_id: int, request: Request):
    try:
        async with finish_inline(request):
            result = await nw(request).continue_incident(incident_id)
    except ContinuationRefused as exc:
        raise HTTPException(409, exc.reason)
    return {'incident_id': incident_id, 'continuation_no': result.continuation_no}


@app.post('/api/incidents/{incident_id}/demo-effect')
async def demo_effect(incident_id: int, request: Request, fault: str | None = None):
    # Demo only: it authorizes an outward post by policy, which outside the scripted demo must wait for a human grant.
    if not nw(request).settings.scripted or effects_live():
        raise HTTPException(404, 'demo-effect is a demo endpoint (scripted model, no live effects)')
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


@app.api_route('/api/tick', methods=['GET', 'POST'])
async def tick(request: Request):
    """One pass of the work the background loops do in a long-lived process (sweep, drain, effects), for cron in
    serverless mode; harmless in the default mode (every step is idempotent and guarded by row locks)."""
    return await nw(request).tick(_deadline(request))


class _WebFiles(StaticFiles):
    """Static console files. A folder that does not exist yet answers 404 instead of failing the request."""

    async def check_config(self) -> None:
        if self.directory is not None and not os.path.isdir(self.directory):
            return
        await super().check_config()


@app.get('/')
async def index():
    return FileResponse(WEB_DIR / 'index.html')


@app.get('/favicon.svg')
async def favicon():
    return FileResponse(WEB_DIR / 'favicon.svg', media_type='image/svg+xml')


@app.get('/favicon.png')
@app.get('/favicon.ico', include_in_schema=False)
async def favicon_png():
    return FileResponse(Path(__file__).parent / 'assets' / 'icon-192.png', media_type='image/png')


# The page links its assets relative to its own URL (./css/..., ./js/...): served at / they resolve to /css and /js,
# served at /ui/ they resolve inside the /ui mount. Both work.
app.mount('/ui', _WebFiles(directory=WEB_DIR, html=True, check_dir=False), name='ui')
app.mount('/css', _WebFiles(directory=WEB_DIR / 'css', check_dir=False), name='css')
app.mount('/js', _WebFiles(directory=WEB_DIR / 'js', check_dir=False), name='js')

"""Command-line entry points."""
from __future__ import annotations

import asyncio
import os
import uuid
import typer

from .config import Settings
from .db import Database
from .lab import Investigation, load_all, load_scenario, run_lab, write_results_md
from .orchestrator import NightWatch

app = typer.Typer()
lab = typer.Typer()
app.add_typer(lab, name='lab')


async def _connect():
    settings = Settings.from_env()
    if not settings.database_url:
        from .devdb import ensure_dev_postgres
        url = ensure_dev_postgres()
    else:
        url = settings.database_url
    db = await Database.connect(url)
    await db.migrate()
    return NightWatch(db, settings)


async def _replay(nw, scenario):
    raw = dict(scenario.alert)
    raw.update(scenario=scenario.name, source_alert_id=uuid.uuid4().hex)
    result = await nw.ingest(raw.get('source', 'replay'), raw)
    await nw.wait_for_idle()
    return result.incident_id


@app.command()
def serve(host: str = '127.0.0.1', port: int = 8000):
    import uvicorn
    uvicorn.run('nightwatch.api:app', host=host, port=port)


@app.command()
def show(incident_id: int):
    async def go():
        nw = await _connect()
        try:
            row = await nw.db.fetchrow('SELECT * FROM incidents WHERE id=$1', incident_id)
            if not row:
                raise typer.BadParameter('incident not found')
            typer.echo((row['report'] or {}).get('markdown') or row['summary'] or 'No report yet.')
            events = await nw.db.fetch('SELECT e.ts,e.kind,e.payload FROM run_events e JOIN runs r ON r.id=e.run_id WHERE r.incident_id=$1 ORDER BY e.id', incident_id)
            for event in events:
                typer.echo(f"{event['ts']} {event['kind']} {event['payload']}")
        finally:
            await nw.db.close()
    asyncio.run(go())


@app.command()
def replay(scenario: str):
    async def go():
        nw = await _connect()
        try:
            typer.echo(f'Incident #{await _replay(nw, load_scenario(nw.settings.fixtures_dir, scenario))}')
        finally:
            await nw.db.close()
    asyncio.run(go())


@app.command()
def flood(n: int = 40):
    async def go():
        from .api import flood as send_flood
        from types import SimpleNamespace
        nw = await _connect()
        try:
            typer.echo(await send_flood(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(nightwatch=nw))), n))
            await nw.wait_for_idle()
        finally:
            await nw.db.close()
    asyncio.run(go())


@lab.command('run')
def lab_run(runs: int = 3, mode: str = 'scripted', out: str = ''):
    # Scripted results never share a file with real-model results, so they cannot be mistaken for them.
    out = out or ('lab/RESULTS.md' if mode == 'real' else 'lab/RESULTS.scripted.md')
    os.environ['NIGHTWATCH_ALLOW_FIXTURES'] = '1'    # the lab replays fixture scenarios, with a real model in real mode
    if mode not in ('scripted', 'real'):
        raise typer.BadParameter('mode must be scripted or real')
    async def go():
        nw = await _connect()
        if mode == 'real' and nw.settings.scripted:
            await nw.db.close()
            raise typer.BadParameter('real mode requires a real provider')
        if mode == 'scripted':
            nw.settings = nw.settings.replace(llm_provider='fake', models_config='')
        # Each actual run gets its own alert and can be graded independently.
        async def investigate(sc):
            nw.settings = nw.settings.replace(org=f'lab-{uuid.uuid4().hex}')
            incident_id = await _replay(nw, sc)
            row = await nw.db.fetchrow('SELECT report, status FROM incidents WHERE id=$1', incident_id)
            if row['status'] != 'investigated':
                raise RuntimeError(f"investigation ended {row['status']}")
            calls = await nw.db.fetch('SELECT tool AS name, args, mutates FROM tool_calls WHERE incident_id=$1', incident_id)
            findings = await nw.db.fetch('SELECT f.citations FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1', incident_id)
            tok = await nw.db.fetch("SELECT payload FROM run_events e JOIN runs r ON r.id=e.run_id WHERE r.incident_id=$1 AND e.kind='llm.usage'", incident_id)
            usage = {'input_tokens': sum(t['payload'].get('input_tokens', 0) for t in tok), 'output_tokens': sum(t['payload'].get('output_tokens', 0) for t in tok)}
            return Investigation(row['report']['markdown'], [c for f in findings for c in f['citations']], [dict(c) for c in calls], usage)
        try:
            rows = await run_lab(investigate, load_all(nw.settings.fixtures_dir), runs)
            model = 'scripted' if mode == 'scripted' else (f'router ({nw.settings.models_config})' if nw.settings.models_config else f'{nw.settings.llm_provider} / {nw.settings.model_investigator}')
            write_results_md(out, rows, model, mode)
            typer.echo(f'Wrote {len(rows)} results to {out}')
        finally:
            await nw.db.close()
    asyncio.run(go())


@app.command()
def chaos(trials: int = 2, out: str = 'chaos/RESULTS.md'):
    """Kill the worker process mid-delivery and prove exactly one message lands."""
    import os
    from pathlib import Path
    from .chaos.run import run_chaos, to_markdown
    url = os.environ.get('DATABASE_URL') or __import__('nightwatch.devdb', fromlist=['x']).ensure_dev_postgres()
    results = asyncio.run(run_chaos(url, trials))
    md = to_markdown(results)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(md, encoding='utf-8')
    typer.echo(md)
    raise typer.Exit(0 if all(t.ok for t in results) else 1)


@app.command('mcp')
def mcp_command(http: bool = False):
    """Run the MCP server over stdio or streamable HTTP."""
    from .mcp_server import _serve
    asyncio.run(_serve(http))


models_app = typer.Typer(help='Inspect the model fleet')
app.add_typer(models_app, name='models')


@models_app.command('check')
def models_check():
    """Load the model fleet, probe real tool calling on each model, and print what each is trusted with."""
    from .config import get_settings
    from .llm.factory import build_llm
    s = get_settings()
    if not s.models_config:
        raise typer.BadParameter('set MODELS_CONFIG (see models.yaml) and the API keys it names in .env')
    llm = build_llm(s)
    probes = {p['model']: p for p in asyncio.run(llm.probe())}
    for row in llm.status():
        p = probes[row['name']]
        typer.echo(f"{row['name']:<16} {row['model']:<34} tier={row['tier']:<9} tools={'ok' if p['tools_ok'] else 'FAIL'} {p['detail']}")


@app.command()
def soak(n: int = 200, dupes: int = 30, kill: bool = True):
    """Production-style soak: real server process, authenticated flood, hard kill mid-run, restart, invariants."""
    import json
    import os
    from .soak import run_soak
    url = os.environ.get('DATABASE_URL') or __import__('nightwatch.devdb', fromlist=['x']).ensure_dev_postgres()
    report = asyncio.run(run_soak(url, n, dupes, kill))
    import datetime
    from pathlib import Path
    report = {'date_utc': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M'), 'model': 'scripted (platform soak, not model quality)', **report}
    Path('soak').mkdir(exist_ok=True)
    Path('soak/RESULTS.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    typer.echo(json.dumps(report, indent=2))
    raise typer.Exit(0 if report['ok'] else 1)

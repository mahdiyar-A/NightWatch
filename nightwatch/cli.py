"""Command-line entry points."""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from typing import Optional
import typer

from .config import Settings
from .db import Database
from .lab import Investigation, load_all, load_scenario, run_lab, write_results_json, write_results_md
from .lab.results import build_meta
from .lab.wire import wire_transport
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
def lab_run(runs: int = 3, mode: str = 'scripted', out: str = '', transport: str = 'direct',
            json_out: str = typer.Option('', '--json', help='also write machine-readable results to this path'),
            tier: str = typer.Option('', help='only scenarios of this tier (easy|medium|hard)'),
            scenario: list[str] = typer.Option([], '--scenario', help='only this scenario (repeatable)'),
            blind: bool = typer.Option(False, help='real mode: judge again on a report with names stripped'),
            price_in: Optional[float] = typer.Option(None, '--price-in', help='USD per million input tokens'),
            price_out: Optional[float] = typer.Option(None, '--price-out', help='USD per million output tokens')):
    # Scripted results never share a file with real-model results, so they cannot be mistaken for them.
    suffix = '' if transport == 'direct' else '.wire'
    out = out or (f'lab/RESULTS{suffix}.md' if mode == 'real' else f'lab/RESULTS.scripted{suffix}.md')
    if mode == 'real':      # free-tier models rest for minutes at a time: wait for them instead of failing, and allow slow runs
        os.environ.setdefault('LLM_WAIT_FOR_QUOTA_S', '1800')
        os.environ.setdefault('ROLE_SECONDS_SCALE', '4')
        os.environ.setdefault('STALL_IDLE_S', '1800')
    os.environ['NIGHTWATCH_ALLOW_FIXTURES'] = '1'    # the lab replays fixture scenarios, with a real model in real mode
    if mode not in ('scripted', 'real'):
        raise typer.BadParameter('mode must be scripted or real')
    if transport not in ('direct', 'wire'):
        raise typer.BadParameter('transport must be direct or wire')
    if blind and mode != 'real':
        raise typer.BadParameter('--blind needs a real judge model (mode real)')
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
            row = await nw.db.fetchrow('SELECT report, status, unfinished_reason FROM incidents WHERE id=$1', incident_id)
            if row['status'] != 'investigated':
                # Keep the stored stop reason and the last recorded error, so a provider failure, a time limit and a
                # stall can be told apart in the published results instead of all reading "unfinished".
                detail = await nw.db.fetchval("SELECT e.payload->>'error' FROM run_events e JOIN runs r ON r.id=e.run_id "
                                              "WHERE r.incident_id=$1 AND e.kind='run.error' ORDER BY e.id DESC LIMIT 1", incident_id)
                raise RuntimeError(f"investigation ended {row['status']} (reason: {row['unfinished_reason'] or 'none recorded'})"
                                   + (f": {detail[:200]}" if detail else ''))
            calls = await nw.db.fetch('SELECT tool AS name, args, mutates FROM tool_calls WHERE incident_id=$1', incident_id)
            findings = await nw.db.fetch('SELECT f.citations FROM findings f JOIN runs r ON r.id=f.run_id WHERE r.incident_id=$1', incident_id)
            tok = await nw.db.fetch("SELECT payload FROM run_events e JOIN runs r ON r.id=e.run_id WHERE r.incident_id=$1 AND e.kind='llm.usage'", incident_id)
            usage = {'input_tokens': sum(t['payload'].get('input_tokens', 0) for t in tok), 'output_tokens': sum(t['payload'].get('output_tokens', 0) for t in tok)}
            report = row['report']
            # Cost only from a price the caller states; a missing price leaves cost unknown rather than zero.
            cost = ((usage['input_tokens'] * (price_in or 0.0) + usage['output_tokens'] * (price_out or 0.0)) / 1e6
                    if price_in is not None or price_out is not None else None)
            return Investigation(report['markdown'], [c for f in findings for c in f['citations']], [dict(c) for c in calls], usage,
                                 report.get('confidence'), [h.get('strength') for h in report.get('hypotheses', [])], cost)
        try:
            scenarios = [sc for sc in load_all(nw.settings.fixtures_dir)
                         if (not scenario or sc.name in scenario) and (not tier or sc.truth.tier == tier)]
            if not scenarios:
                raise typer.BadParameter('no scenario matches --scenario/--tier')
            judge = await nw._shared_llm() if blind else None
            with (wire_transport(nw.settings.fixtures_dir) if transport == 'wire' else contextlib.nullcontext()):
                rows = await run_lab(investigate, scenarios, runs, llm=judge, blind=blind)
            model = 'scripted' if mode == 'scripted' else (f'router ({nw.settings.models_config})' if nw.settings.models_config else f'{nw.settings.llm_provider} / {nw.settings.model_investigator}')
            write_results_md(out, rows, model, mode, transport=transport)
            if json_out:
                write_results_json(json_out, rows, build_meta(model, mode, transport, runs))
            passed = sum(r.passed for r in rows)
            typer.echo(f'Wrote {len(rows)} results to {out}')
            typer.echo(f'{passed}/{len(rows)} runs passed ' + ('through the Prometheus/Loki/Kubernetes/GitHub wire protocols' if transport == 'wire' else 'reading fixtures directly'))
        finally:
            await nw.db.close()
    asyncio.run(go())


@lab.command('compare')
def lab_compare(baseline: str = typer.Option(..., '--baseline'), current: str = typer.Option(..., '--current'),
                max_drop: float = typer.Option(0.0, help='passes a scenario may lose before the gate fails'),
                allow_missing: bool = typer.Option(False, help='baseline scenarios absent from current are not failures')):
    """Regression gate: exit 1 if any scenario passes fewer runs, gains confidently-wrong runs, or loses coverage."""
    from .lab.compare import CompareError, compare, load_results, write_step_summary
    try:
        result = compare(load_results(baseline), load_results(current), max_drop=max_drop, allow_missing=allow_missing)
    except CompareError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    typer.echo(result.markdown())
    write_step_summary(result)
    raise typer.Exit(0 if result.ok else 1)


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


@lab.command('merge')
def lab_merge(inputs: list[str], out_json: str = 'lab/results.json', out_md: str = 'lab/RESULTS.md'):
    """Combine real-model lab runs (JSON from `lab run --json`) into the published results files."""
    from .lab.merge import write
    m = write(inputs, out_json, out_md)
    t = m['totals']
    typer.echo(f"{t['attempts']} attempts, {t['graded']} graded, {t['passed']} passed, {t['ungraded']} not graded -> {out_json}, {out_md}")

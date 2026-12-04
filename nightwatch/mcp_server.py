"""Read-only MCP access to incident investigations and fixture runbooks."""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .admission import drain_loop
from .config import Settings
from .db import Database
from .lab import load_scenario
from .liveness import sweeper_loop
from .orchestrator import NightWatch
from .providers.fixtures import FixtureProvider
from .safety import redact_obj


def _output(value):
    # Redact before truncating, including secrets that straddle the boundary.
    cleaned = redact_obj(value)
    encoded = json.dumps(cleaned, ensure_ascii=True, default=str)
    if len(encoded) <= 20000:
        return cleaned
    # Encode the excerpt again so escaping cannot make the response exceed the cap.
    excerpt = encoded[:4000]
    return {'truncated': True, 'content': excerpt}


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    return value.strip()


class MCPTools:
    def __init__(self, nw):
        self.nw = nw
        # Fail closed: investigations submitted here must never dispatch effects. The empty intent is stored with
        # the report, so an API process on the same database does not backfill effects for them either.
        nw.effect_kinds = ()

        async def no_effects(*args, **kwargs):
            return None
        nw._create_effects = no_effects

    async def investigate(self, alert_title: str, service: str, severity: str = 'high', scenario: str | None = None):
        title, service = _text(alert_title, 'alert_title'), _text(service, 'service')
        severity = _text(severity, 'severity').lower()
        if severity not in {'critical', 'high', 'medium', 'low', 'info'}:
            raise ValueError('severity must be critical, high, medium, low, or info')
        raw = {'title': title, 'service': service, 'severity': severity, 'source_alert_id': uuid.uuid4().hex}
        if scenario is not None:
            scenario = _text(scenario, 'scenario')
            if scenario in {'.', '..'} or '/' in scenario or '\\' in scenario:
                raise ValueError('invalid scenario')
            try:
                load_scenario(self.nw.settings.fixtures_dir, scenario)
            except (ValueError, OSError) as exc:
                raise ValueError('scenario not found or invalid') from exc
            raw['scenario'] = scenario
        result = await self.nw.ingest('mcp', raw)
        status = await self.nw.db.fetchval('SELECT status FROM incidents WHERE id=$1', result.incident_id)
        return _output({'incident_id': result.incident_id, 'status': status})

    async def get_incident(self, incident_id: int):
        if isinstance(incident_id, bool) or not isinstance(incident_id, int) or incident_id < 1:
            raise ValueError('incident_id must be a positive integer')
        row = await self.nw.db.fetchrow('SELECT status, report FROM incidents WHERE id=$1', incident_id)
        if not row:
            raise ValueError('incident not found')
        report = row['report'] or {}
        return _output({'status': row['status'], 'confidence': report.get('confidence'),
                        'report_markdown': report.get('markdown'), 'not_checked': report.get('not_checked', [])})

    async def list_incidents(self, limit: int = 20):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('limit must be an integer between 1 and 100')
        rows = await self.nw.db.fetch('SELECT id,status,severity,service,title FROM incidents ORDER BY id DESC LIMIT $1', limit)
        return _output([dict(row) for row in rows])

    async def search_runbooks(self, query: str):
        query = _text(query, 'query')
        root = Path(self.nw.settings.fixtures_dir)
        provider = FixtureProvider(root)
        # Scenario runbooks share the same keyword scoring and top-ten semantics.
        for directory in sorted(root.iterdir()):
            if directory.is_dir() and (directory / 'runbooks').is_dir():
                provider.runbooks.extend(FixtureProvider(directory).runbooks)
        result = await provider.call('runbook_search', {'query': query}, None)
        if result.is_error:
            raise ValueError('runbook search failed')
        return _output([{'id': item['id'], 'snippet': item['text'][:1000]}
                        for item in json.loads(result.content)['results']])


def build_server(nw):
    server = FastMCP('NightWatch')
    tools = MCPTools(nw)
    for fn in (tools.investigate, tools.get_incident, tools.list_incidents, tools.search_runbooks):
        server.tool()(fn)
    return server


async def _serve(http: bool):
    settings = Settings.from_env()
    if not settings.database_url:
        from .devdb import ensure_dev_postgres
        url = ensure_dev_postgres()
    else:
        url = settings.database_url
    db = await Database.connect(url)
    nw = None
    try:
        await db.migrate()
        nw = NightWatch(db, settings)
        server = build_server(nw)
        # Do not start the effect recovery loop: it can dispatch existing effects.
        nw.loops = [asyncio.create_task(drain_loop(db, settings, start_run=nw.start_run, stop=nw.stop_event)),
                    asyncio.create_task(sweeper_loop(db, settings, nw.stop_event))]
        if http:
            await server.run_streamable_http_async()
        else:
            await server.run_stdio_async()
    finally:
        if nw is not None:
            await nw.stop()
        await db.close()


def main():
    parser = argparse.ArgumentParser(description='Run the NightWatch MCP server')
    parser.add_argument('--http', action='store_true', help='use streamable HTTP instead of stdio')
    args = parser.parse_args()
    asyncio.run(_serve(args.http))


if __name__ == '__main__':
    main()

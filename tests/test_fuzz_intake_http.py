"""HTTP intake fuzzing with replay and persisted-text checks."""
import asyncio
import json
from urllib.parse import quote

import httpx
from hypothesis import HealthCheck, example, given, settings, strategies as st

from nightwatch.api import app
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch
from test_fuzz_intake_normalize import json_values


async def test_http_adversarial(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode='off', max_per_window=1000))
    app.state.nightwatch = nw
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://t') as client:
        async def exercise(source, body):
            path = '/alerts/' + quote(source, safe='', errors='surrogatepass')
            encoded = json.dumps(body, ensure_ascii=True).encode()
            before = await db.fetchval('SELECT count(*) FROM alerts')
            response = await client.post(path, content=encoded, headers={'content-type': 'application/json'})
            assert response.status_code in {200, 307, 308, 400, 401, 404, 405, 413, 422}, (source, response.status_code, response.text)
            after = await db.fetchval('SELECT count(*) FROM alerts')
            if response.status_code == 200:
                replay = await client.post(path, content=encoded, headers={'content-type': 'application/json'})
                assert replay.status_code == 200
                assert await db.fetchval('SELECT count(*) FROM alerts') == after
                rows = await db.fetch('SELECT source, source_alert_id, title, service, severity, payload FROM alerts')
                def check_text(value):
                    if isinstance(value, str):
                        assert '\0' not in value
                    elif isinstance(value, dict):
                        for key, item in value.items():
                            check_text(key)
                            check_text(item)
                    elif isinstance(value, list):
                        for item in value:
                            check_text(item)
                for row in rows:
                    check_text(dict(row))
            else:
                assert after == before

        @given(st.text(min_size=1, max_size=80), json_values)
        @example('test', {'title': 'a\0b', 'service': 's'})
        @example('test', {'title': '\ud800'})
        @example('test', {'blob': 'x' * 1_000_001})
        @settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
        def run(source, body):
            asyncio.run_coroutine_threadsafe(exercise(source, body), loop).result(timeout=20)

        try:
            await asyncio.to_thread(run)
            deep = b'{"payload":' + b'[' * 500 + b'0' + b']' * 500 + b'}'
            response = await client.post('/alerts/test', content=deep, headers={'content-type': 'application/json'})
            assert response.status_code in {200, 307, 308, 400, 401, 404, 405, 413, 422}
            if response.status_code == 200:
                count = await db.fetchval('SELECT count(*) FROM alerts')
                replay = await client.post('/alerts/test', content=deep, headers={'content-type': 'application/json'})
                assert replay.status_code == 200
                assert await db.fetchval('SELECT count(*) FROM alerts') == count
        finally:
            await nw.wait_for_idle()



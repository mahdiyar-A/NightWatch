import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI

from nightwatch.config import Settings
from nightwatch.effects.fakes import FakeSlack
from nightwatch.effects.providers import SlackEffects
from nightwatch.liveness import ContinuationRefused
from nightwatch.slack_app import build_report_blocks, report_payload, router


def signed(body, timestamp=None, secret='secret'):
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), b'v0:' + stamp.encode() + b':' + body, hashlib.sha256).hexdigest()
    return {'X-Slack-Request-Timestamp': stamp, 'X-Slack-Signature': 'v0=' + digest}


@pytest.fixture
def app(db, monkeypatch):
    monkeypatch.setenv('SLACK_SIGNING_SECRET', 'secret')
    app = FastAPI()
    app.include_router(router)
    app.state.nightwatch = SimpleNamespace(db=db, slack_channel='test')
    return app


@pytest.mark.asyncio
async def test_signatures_and_challenge(app, monkeypatch):
    body = json.dumps({'type': 'url_verification', 'challenge': 'abc'}).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/slack/events', content=body, headers=signed(body))
        assert response.json() == {'challenge': 'abc'}
        assert (await client.post('/slack/events', content=body)).status_code == 401
        assert (await client.post('/slack/events', content=body, headers=signed(body, secret='bad'))).status_code == 401
        assert (await client.post('/slack/events', content=body, headers=signed(body, time.time() - 301))).status_code == 401
        monkeypatch.delenv('SLACK_SIGNING_SECRET')
        assert (await client.post('/slack/events', content=body, headers=signed(body))).status_code == 503
        assert (await client.post('/slack/interactions', content=body, headers=signed(body))).status_code == 503


def interaction(action, trigger, incident=1):
    payload = {'type': 'block_actions', 'trigger_id': trigger, 'user': {'id': 'U1'},
               'actions': [{'action_id': action, 'value': str(incident), 'action_ts': '1.0'}],
               'response_url': 'https://hooks.slack.com/actions/example'}
    return urlencode({'payload': json.dumps(payload)}).encode()


@pytest.mark.asyncio
async def test_clicks_and_refusal(app, db, monkeypatch):
    from nightwatch import slack_app
    await db.execute('TRUNCATE slack_interactions, incident_feedback RESTART IDENTITY')
    incident = await db.fetchval("INSERT INTO incidents(status, continuation_count) VALUES('unfinished', $1) RETURNING id", Settings().max_continuations)
    calls, replies = [], []
    async def refuse(i):
        calls.append(i)
        raise ContinuationRefused('limit_reached')
    async def reply(url, text):
        replies.append(text)
    app.state.nightwatch.continue_incident = refuse
    monkeypatch.setattr(slack_app, '_reply', reply)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for action, trigger in [('continue_investigation', 'one'), ('continue_investigation', 'one'), ('wrong_root_cause', 'two'), ('wrong_root_cause', 'three'), ('acknowledge', 'four')]:
            body = interaction(action, trigger, incident)
            assert (await client.post('/slack/interactions', content=body, headers=signed(body))).status_code == 200
    assert calls == [incident]
    assert 'limit_reached' in replies[0]
    assert await db.fetchval('SELECT count(*) FROM incident_feedback WHERE incident_id=$1', incident) == 2


@pytest.mark.asyncio
async def test_report_and_effect_blocks(app, db):
    incident = await db.fetchval("INSERT INTO incidents(summary, report) VALUES($1,$2) RETURNING id", 'Summary', {'confidence': 'weak', 'not_checked': [{'reason': 'logs unavailable'}]})
    payload = await report_payload(app.state.nightwatch, incident)
    blocks = payload['blocks']
    assert [block['type'] for block in blocks] == ['header', 'section', 'context', 'actions']
    assert 'logs unavailable' in blocks[2]['elements'][0]['text']
    assert [b['action_id'] for b in blocks[3]['elements']] == ['continue_investigation', 'wrong_root_cause', 'acknowledge']
    assert all(b['value'] == str(incident) for b in blocks[3]['elements'])
    fake = FakeSlack()
    await SlackEffects(fake).apply('post', SimpleNamespace(delivery_id='id'), payload)
    assert fake.messages['test'][0]['blocks'] == blocks

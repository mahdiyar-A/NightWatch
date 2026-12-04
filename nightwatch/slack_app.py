"""Signed Slack events and interactive incident controls."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from .effects.neutralize import slack_text
from .liveness import ContinuationRefused
from .memory import apply_feedback

router = APIRouter()
log = logging.getLogger(__name__)


def build_report_blocks(incident_id, summary, confidence, not_checked):
    # Every model-derived string is neutralised (Slack escaping, no broadcasts, defanged links) before posting.
    gaps = [slack_text(g.get('reason', g)) if isinstance(g, dict) else slack_text(g) for g in (not_checked or [])]
    context = ('Not checked: ' + ('; '.join(gaps) if gaps else 'None reported'))[:2000]
    return [
        {'type': 'header', 'text': {'type': 'plain_text', 'text': f'Incident {incident_id} report'}},
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': f'{slack_text(summary or "No summary available")}\n\n*Confidence:* {slack_text(confidence or "inconclusive")}'[:3000]}},
        {'type': 'context', 'elements': [{'type': 'mrkdwn', 'text': context}]},
        {'type': 'actions', 'elements': [
            {'type': 'button', 'action_id': action, 'text': {'type': 'plain_text', 'text': label}, 'value': str(incident_id)}
            for action, label in [('continue_investigation', 'Continue investigation'), ('wrong_root_cause', 'Wrong root cause'), ('acknowledge', 'Acknowledge')]
        ]},
    ]


async def report_payload(nw, incident_id) -> dict:
    row = await nw.db.fetchrow('SELECT summary, report FROM incidents WHERE id=$1', incident_id)
    if row is None:
        raise ValueError(f'incident {incident_id} not found')
    report = row['report'] or {}
    summary = report.get('summary') or row['summary'] or 'No summary available'
    return {'channel': nw.slack_channel, 'text': slack_text(summary)[:3000],
            'blocks': build_report_blocks(incident_id, summary, report.get('confidence'), report.get('not_checked'))}


async def _verified_body(request: Request) -> bytes:
    secret = os.getenv('SLACK_SIGNING_SECRET')
    if not secret:
        # Without a signing secret no request can be authenticated.
        raise HTTPException(status_code=503, detail='Slack signing secret unavailable')
    body = await request.body()
    timestamp = request.headers.get('X-Slack-Request-Timestamp', '')
    signature = request.headers.get('X-Slack-Signature', '')
    try:
        valid_time = abs(time.time() - int(timestamp)) <= 300
    except ValueError:
        valid_time = False
    expected = 'v0=' + hmac.new(secret.encode(), b'v0:' + timestamp.encode() + b':' + body, hashlib.sha256).hexdigest()
    if not valid_time or not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail='Invalid Slack signature')
    return body


@router.post('/slack/events')
async def events(request: Request):
    body = await _verified_body(request)
    try:
        event = json.loads(body)
        if event.get('type') == 'url_verification':
            return {'challenge': event.get('challenge')}
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail='Invalid event')
    return {'ok': True}


async def _reply(response_url, text):
    # Only send the signed response URL to Slack's HTTPS endpoint.
    url = urlsplit(response_url or '')
    if url.scheme != 'https' or url.hostname != 'hooks.slack.com' or url.port not in (None, 443):
        log.warning('Cannot send interaction response: invalid response URL')
        return
    async with httpx.AsyncClient(timeout=5.0) as client:
        await client.post(response_url, json={'response_type': 'ephemeral', 'text': text})


async def _handle(nw, interaction_id, action, incident_id, user_id, response_url):
    try:
        claimed = await nw.db.fetchval('INSERT INTO slack_interactions(id) VALUES($1) ON CONFLICT DO NOTHING RETURNING id', interaction_id)
        if not claimed:
            return
        if action == 'continue_investigation':
            try:
                await nw.continue_incident(incident_id)
            except ContinuationRefused as exc:
                await _reply(response_url, f'Cannot continue investigation: {exc.reason}')
        else:
            recorded = await nw.db.fetchval('INSERT INTO incident_feedback(incident_id, kind, user_id, value) VALUES($1,$2,$3,$4) ON CONFLICT (incident_id, kind, user_id) DO NOTHING RETURNING id', incident_id, action, user_id, action)
            if recorded is not None:
                # A repeated click by the same person was already counted once; only a new click moves trust.
                await apply_feedback(nw.db, incident_id, action)
    except Exception:
        log.exception('Slack interaction failed')
        # Do not consume the click silently: release the claim so a redelivery can retry, and tell the user.
        try:
            await nw.db.execute('DELETE FROM slack_interactions WHERE id=$1', interaction_id)
            await _reply(response_url, 'NightWatch could not process that action; please try again.')
        except Exception:
            log.exception('Slack interaction cleanup failed')


@router.post('/slack/interactions')
async def interactions(request: Request, background_tasks: BackgroundTasks):
    body = await _verified_body(request)
    try:
        payload = json.loads(parse_qs(body.decode('utf-8'))['payload'][0])
        if payload.get('type') != 'block_actions':
            return {'ok': True}
        action = payload['actions'][0]
        action_id = action['action_id']
        if action_id not in ('continue_investigation', 'wrong_root_cause', 'acknowledge'):
            return {'ok': True}
        incident_id = int(action['value'])
        user_id = payload['user']['id']
        stable = payload.get('trigger_id') or (f"{action['action_ts']}:{user_id}:{action_id}" if action.get('action_ts') else None)
        if not stable or not user_id or incident_id <= 0:
            raise ValueError('missing identity')
    except (ValueError, KeyError, IndexError, TypeError, UnicodeError):
        raise HTTPException(status_code=400, detail='Invalid interaction')
    background_tasks.add_task(_handle, request.app.state.nightwatch, stable, action_id, incident_id, user_id, payload.get('response_url'))
    return {'ok': True}

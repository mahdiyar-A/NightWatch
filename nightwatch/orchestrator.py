"""Coordinate intake, watched investigations, and durable effects."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from dataclasses import asdict
from pathlib import Path

from .admission import build_request, drain_loop
from .adapters.registry import build_registry_from_env
from .agents.contracts import AgentEnv
from .agents.roles import default_registry
from .config import Settings
from .dispatch import run_investigation
from .effects import EffectExecutor, SlackEffects, TicketCommentEffects
from .effects.fakes import FakeSlack, FakeIssues, FaultPlan
from .gateway import Gateway
from .intake import ingest_alert
from .journal import Journal
from .telemetry import tracer
from .lab import load_scenario
from .liveness import (EvidenceReplayGateway, InvestigationStopped, ProgressTracker,
                       mark_run_failed, request_continuation, run_watched, sweeper_loop)
from .llm.factory import build_llm
from .llm.metered import MeteredLLM
from .providers.fixtures import FixtureProvider
from .safety import check_input, redact_obj, wrap_untrusted

log = logging.getLogger(__name__)


class NightWatch:
    def __init__(self, db, settings: Settings, llm_factory=build_llm):
        self.db, self.settings, self.llm_factory = db, settings, llm_factory
        self.journal = Journal(db)
        self.roles = default_registry()
        self.slack, self.tickets = FakeSlack(), FakeIssues()
        slack_api = self.slack
        self.slack_channel = os.getenv('SLACK_CHANNEL', 'nightwatch')
        if os.getenv('SLACK_BOT_TOKEN'):   # real Slack when configured; the in-memory fake otherwise (demo)
            from .effects.clients import SlackWebClient
            slack_api = SlackWebClient(os.environ['SLACK_BOT_TOKEN'])
        self.effects = EffectExecutor(db, [SlackEffects(slack_api), TicketCommentEffects(self.tickets)], journal=self.journal)
        self.tasks = set()
        self._llm, self._llm_lock = None, asyncio.Lock()
        self.loops = []
        self.stop_event = asyncio.Event()

    async def start(self):
        self.stop_event.clear()
        self.loops = [asyncio.create_task(drain_loop(self.db, self.settings, start_run=self.start_run, stop=self.stop_event)),
                      asyncio.create_task(sweeper_loop(self.db, self.settings, self.stop_event)),
                      asyncio.create_task(self._effect_loop())]

    async def stop(self):
        self.stop_event.set()
        await asyncio.gather(*self.loops, return_exceptions=True)
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        self.loops = []

    async def wait_for_idle(self):
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    async def _effect_loop(self):
        while not self.stop_event.is_set():
            try:
                await self._backfill_effects()
                await self.effects.recover_in_flight()
                await self.effects.run_pending()
            except Exception:
                log.exception('effect recovery failed')
            try:
                await asyncio.wait_for(self.stop_event.wait(), self.settings.drain_interval_s)
            except TimeoutError:
                pass

    async def _shared_llm(self):
        """One model client for the process, so router health (circuit breaker) survives across runs and the
        tool-calling probe runs once."""
        async with self._llm_lock:
            if self._llm is None:
                llm = self.llm_factory(self.settings)
                if hasattr(llm, 'probe'):
                    for r in await llm.probe():
                        await self.journal.append(None, 'model.probe', r)
                self._llm = llm
            return self._llm

    async def ingest(self, source, raw):
        return await ingest_alert(self.db, self.settings, source, raw, start_run=self.start_run)

    async def start_run(self, incident_id, request):
        # The intake request omits payload, so recover the scenario from its stored alert.
        payload = await self.db.fetchval('SELECT payload FROM alerts WHERE incident_id=$1 ORDER BY id LIMIT 1', incident_id) or {}
        nested = payload.get('payload') if isinstance(payload.get('payload'), dict) else {}
        scenario_name = request.get('scenario') or payload.get('scenario') or nested.get('scenario') or 'oom_killed'
        if Path(scenario_name).name != scenario_name:
            raise ValueError('invalid scenario')
        snapshot = asdict(self.settings)
        snapshot.pop('llm_api_key', None)
        async with self.db.transaction() as conn:
            run_id = await conn.fetchval("INSERT INTO runs(incident_id,org,worker_id,deadline_at,config_snapshot,kind) VALUES($1,$2,$3,clock_timestamp()+make_interval(secs => $4::float8),$5,$6) RETURNING id", incident_id, request.get('org', self.settings.org), f'{socket.gethostname()}:{os.getpid()}', float(self.settings.run_timeout_s), redact_obj(snapshot), 'continuation' if request.get('_prior') is not None else 'investigation')
            # Only the holder of the reservation may start: if the drain already reclaimed it (a very late starter),
            # this start loses and must not run a second investigation. Continuations start from 'unfinished'.
            claimed = await conn.fetchval("UPDATE incidents SET status='running', unfinished_reason=NULL WHERE id=$1 AND status IN ('dispatched','unfinished') RETURNING id", incident_id)
            if claimed is None:
                raise RuntimeError(f'incident {incident_id} is no longer reserved for this start')
        task = asyncio.create_task(self._run(run_id, incident_id, request, scenario_name))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return run_id

    async def _run(self, run_id, incident_id, request, scenario_name):
        with tracer().start_as_current_span('incident.run') as span:
            span.set_attribute('nightwatch.run_id', run_id)
            span.set_attribute('nightwatch.incident_id', incident_id)
            await self._run_inner(run_id, incident_id, request, scenario_name)

    async def _run_inner(self, run_id, incident_id, request, scenario_name):
        try:
            text = request.get('brief', '')
            payloads = await self.db.fetch('SELECT payload FROM alerts WHERE incident_id=$1', incident_id)
            rail = check_input(text + '\n' + json.dumps([r['payload'] for r in payloads], default=str))
            if not rail.allowed:
                await self.journal.append(run_id, 'input.blocked', {'rule_id': rail.rule_id})
                await mark_run_failed(self.db, run_id, 'error', rail.rule_id)
                return
            scenario = load_scenario(self.settings.fixtures_dir, scenario_name)
            if self.settings.scripted:
                from .demo import ScriptedLLM
                llm = ScriptedLLM(scenario)
            else:
                llm = await self._shared_llm()
            # Real read-only adapters (Prometheus/Loki/Kubernetes/GitHub) win where configured; fixtures cover the rest.
            llm = meter = MeteredLLM(llm)
            registry = build_registry_from_env(self.settings, FixtureProvider.for_scenario(self.settings.fixtures_dir, scenario_name))
            gateway = Gateway(registry, llm, self.db, self.settings, journal=self.journal)
            if request.get('_prior') is not None:
                gateway = EvidenceReplayGateway(gateway, request['_prior'])
            tracker = ProgressTracker(self.settings)
            env = AgentEnv(self.db, self.journal, llm, gateway, self.roles, self.settings, run_id, incident_id, request.get('org', self.settings.org), tracker)
            report = await run_watched(run_investigation(env, wrap_untrusted(text), request.get('severity'), request.get('services', [])), db=self.db, settings=self.settings, run_id=run_id, tracker=tracker)
            await self.journal.append(run_id, 'llm.usage', {'input_tokens': meter.usage.input_tokens, 'output_tokens': meter.usage.output_tokens})
            data = report.to_dict()
            data['markdown'] = report.to_markdown()
            if request.get('_previous'):
                data['markdown'] = request['_previous'] + '\n\n## Continuation\n\n' + data['markdown']
            data = redact_obj(data)
            reason = report.unfinished_reason
            async with self.db.transaction() as conn:
                row = await conn.fetchrow("UPDATE runs SET status=$2, ended_at=clock_timestamp(), stop_reason=$3 WHERE id=$1 AND status='running' RETURNING id", run_id, 'failed' if reason else 'completed', reason)
                if not row:
                    return
                await conn.execute('UPDATE incidents SET status=$2, unfinished_reason=$3, report=$4, summary=$5 WHERE id=$1', incident_id, 'unfinished' if reason else 'investigated', reason, data, data['summary'])
            if not reason:
                try:
                    await self._create_effects(run_id, incident_id, data['summary'])
                except Exception:
                    log.exception('effect dispatch failed for incident %s', incident_id)
        except InvestigationStopped:
            pass
        except asyncio.CancelledError:
            await mark_run_failed(self.db, run_id, 'interrupted', 'worker stopped')
        except Exception as exc:
            log.exception('investigation failed run=%s', run_id)
            await self.journal.append(run_id, 'run.error', redact_obj({'error': str(exc)[:500]}))
            await mark_run_failed(self.db, run_id, 'error', str(redact_obj(str(exc)))[:500])

    async def _backfill_effects(self):
        """Outbox-style safety net: the report commits before its effects are created, so a crash in between would
        leave an investigated incident that never notified anyone. Any such incident gets its effects here
        (creation is idempotent per delivery id, so concurrent or repeated passes cannot duplicate)."""
        rows = await self.db.fetch(
            "SELECT i.id, i.summary, (SELECT max(id) FROM runs WHERE incident_id=i.id) AS run_id FROM incidents i "
            "WHERE i.status='investigated' AND i.report IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM effects e WHERE e.incident_id=i.id) ORDER BY i.id LIMIT 20")
        for r in rows:
            if r['run_id'] is not None:
                await self._create_effects(r['run_id'], r['id'], r['summary'] or '')

    async def _create_effects(self, run_id, incident_id, summary):
        from .slack_app import report_payload
        rp = await report_payload(self, incident_id)       # report text plus Continue / Wrong root cause / Acknowledge buttons
        for kind, payload in [('slack', {'channel': rp['channel'], 'text': rp['text'], 'blocks': rp['blocks']}), ('ticket_comment', {'repo': 'nightwatch', 'issue': str(incident_id), 'body': summary})]:
            effect = await self.effects.create_effect(run_id, kind, {'incident_id': incident_id}, redact_obj(payload), incident_id=incident_id, stable_target=str(incident_id))
            # Outward actions need an explicit grant: automatic only in demo mode or when the operator opts in.
            if self.settings.scripted or os.getenv('EFFECTS_AUTO_AUTHORIZE') == '1':
                await self.effects.authorize(effect.delivery_id, 'auto-authorize policy')
                await self.effects.dispatch_effect(effect.delivery_id)

    async def continue_incident(self, incident_id):
        async def start(req):
            async with self.db.pool.acquire() as conn:
                request = await build_request(conn, incident_id)
            from .liveness import load_partial_report
            request.update(brief=req.prompt, _prior=req.prior_calls, _previous=await load_partial_report(self.db, incident_id))
            await self.start_run(incident_id, request)
        return await request_continuation(self.db, incident_id, self.settings, start)

    async def demo_effect(self, incident_id, fault=None):
        run_id = await self.db.fetchval('SELECT id FROM runs WHERE incident_id=$1 ORDER BY id DESC LIMIT 1', incident_id)
        if not run_id:
            raise LookupError('incident has no run')
        effect = await self.effects.create_effect(run_id, 'slack', {'incident_id': incident_id, 'purpose': 'demo'}, {'channel': 'demo', 'text': f'Incident {incident_id} demo'}, incident_id=incident_id, stable_target=f'demo:{incident_id}')
        await self.effects.authorize(effect.delivery_id, 'demo policy')
        self.slack.faults = FaultPlan(mode=fault or 'duplicate_on_replay')
        effect = await self.effects.dispatch_effect(effect.delivery_id)
        if effect.outcome == 'unknown':
            effect = await self.effects.reconcile_effect(effect.delivery_id)
        return effect

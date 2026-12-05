"""Coordinate intake, watched investigations, and durable effects."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import socket
import time
from dataclasses import asdict
from pathlib import Path

from .admission import build_request, drain_loop, drain_once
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
                       mark_run_failed, request_continuation, run_watched, sweep_once, sweeper_loop)
from .llm.factory import build_llm
from .llm.metered import MeteredLLM
from .memory import MemoryProvider, after_report as memory_after_report, enabled as memory_enabled
from .providers.fixtures import FixtureProvider
from .safety import check_input, redact_obj, wrap_untrusted

log = logging.getLogger(__name__)

EFFECT_KINDS = ('slack', 'ticket_comment')
BACKFILL_MAX_FAILURES = 5     # an incident whose effect creation keeps raising is parked (logged), not retried forever

# Runs started inside the current request (serverless mode): start_run adds its task here when a caller opened a
# bucket with track_runs(), so that request can wait for exactly the runs it started.
_STARTED: contextvars.ContextVar[list | None] = contextvars.ContextVar('nightwatch_started_runs', default=None)


class track_runs:
    """Collect the run tasks started inside this block (in this task's context)."""

    def __enter__(self) -> list:
        self.bucket: list = []
        self._token = _STARTED.set(self.bucket)
        return self.bucket

    def __exit__(self, *exc) -> None:
        _STARTED.reset(self._token)


async def wait_runs(tasks: list, deadline: float) -> dict[str, int]:
    """Wait for the given run tasks until they finish or the monotonic deadline passes. Unfinished runs are NOT
    cancelled: if the platform then freezes or kills the function, the run's heartbeat stops and the sweeper
    (a later /api/tick) marks it interrupted, exactly as for a crashed worker."""
    pending = [t for t in tasks if not t.done()]
    remaining = deadline - time.monotonic()
    if pending and remaining > 0:
        _, still = await asyncio.wait(pending, timeout=remaining)
        pending = list(still)
    return {'started': len(tasks), 'finished': len(tasks) - len(pending), 'pending': len(pending)}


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
        # Which outward effects a completed investigation intends. Stored with the report (same transaction), so
        # the backfill re-creates exactly the missing intended kinds and nothing for a process that disabled them.
        self.effect_kinds: tuple[str, ...] = EFFECT_KINDS
        self._backfill_failures: dict[int, int] = {}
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

    async def effects_pass(self) -> dict[str, bool]:
        """One backfill + crash recovery + reconcile/dispatch pass. Each phase fails on its own: a broken backfill
        must not stop crash recovery, reconciliation or dispatch. Returns which phases succeeded."""
        ok = {}
        for name, phase in (('backfill', self._backfill_effects), ('recover', self.effects.recover_in_flight),
                            ('dispatch', self.effects.run_pending)):
            try:
                await phase()
                ok[name] = True
            except Exception:
                ok[name] = False
                log.exception('effect %s phase failed', name)
        return ok

    async def tick(self, deadline: float) -> dict:
        """Serverless replacement for the three background loops (called by cron through /api/tick): one sweeper
        pass, one drain pass, one effects pass, then wait for the runs this tick started until the deadline.

        A serverless function killed by its platform timeout is the same failure as a crashed worker: its runs stop
        heart-beating and the next tick's sweeper marks them interrupted (the incident becomes unfinished with that
        stored reason, continuable by a human), and an effect left `started` is declared unknown and reconciled
        by the effects pass before anything is written again. Nothing here assumes the previous tick finished."""
        out: dict = {}
        try:
            swept = await sweep_once(self.db, self.settings)
            out['swept'] = {'interrupted': swept.interrupted, 'time_limit': swept.time_limit,
                            'stale_dispatch': swept.stale_dispatch}
        except Exception:
            log.exception('tick sweep failed')
            out['swept'] = None
        with track_runs() as started:
            try:
                drained = await drain_once(self.db, self.settings, start_run=self.start_run)
                out['drain'] = {'started': drained.started, 'failed': drained.failed, 'abandoned': drained.abandoned,
                                'blocked_reason': drained.blocked_reason}
            except Exception:
                log.exception('tick drain failed')
                out['drain'] = None
        out['effects'] = await self.effects_pass()
        out['runs'] = await wait_runs(started, deadline)
        if started and time.monotonic() < deadline:
            await self.effects_pass()    # settle what the finished runs owe (backfill + dispatch)
        return out

    async def _effect_loop(self):
        while not self.stop_event.is_set():
            await self.effects_pass()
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

    def fixtures_allowed(self) -> bool:
        return self.settings.scripted or os.getenv('NIGHTWATCH_ALLOW_FIXTURES') == '1'

    async def start_run(self, incident_id, request):
        # The intake request omits payload, so recover the scenario from its stored alert.
        payload = await self.db.fetchval('SELECT payload FROM alerts WHERE incident_id=$1 ORDER BY id LIMIT 1', incident_id) or {}
        nested = payload.get('payload') if isinstance(payload.get('payload'), dict) else {}
        # Fixture scenarios are for the demo and the lab only. In live mode an alert must never be able to select
        # replayable fixture data (it would let an alert body choose the "evidence" an investigation cites).
        scenario_name = None
        if self.fixtures_allowed():
            scenario_name = request.get('scenario') or payload.get('scenario') or nested.get('scenario') or 'oom_killed'
            if Path(scenario_name).name != scenario_name:
                raise ValueError('invalid scenario')
        snapshot = asdict(self.settings)
        snapshot.pop('llm_api_key', None)
        snapshot.pop('database_url', None)     # a DSN can carry a short password the generic redaction rule misses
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
        bucket = _STARTED.get()
        if bucket is not None:
            bucket.append(task)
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
            # ensure_ascii=False: escaped non-ASCII (ｉ...) would hide fullwidth text from the rail's normalisation.
            # A continuation brief is fixed text plus the earlier report fenced as data; scanning that report would make
            # every continuation of a report that merely quotes suspicious text fail, so only the alerts are scanned.
            scanned = '' if request.get('_prior') is not None else text
            rail = check_input(scanned + '\n' + json.dumps([r['payload'] for r in payloads], default=str, ensure_ascii=False))
            quarantine = None
            if not rail.allowed:
                # Quarantine, don't abort: failing the whole run would let anyone suppress the investigation of a real
                # outage by putting injection text in an alert. The suspicious text never reaches a model; the run
                # continues from the structured fields (service, severity) with read-only tools, and says so.
                quarantine = rail.rule_id
                await self.journal.append(run_id, 'input.quarantined', {'rule_id': rail.rule_id})
                text = ('The alert text was withheld because it matched the input check (' + rail.rule_id + '): it read '
                        'like instructions to the model, not like an incident description. Investigate from the '
                        'structured fields only (service(s): ' + ', '.join(request.get('services') or ['unknown'])
                        + '; severity: ' + str(request.get('severity')) + ').')
            if self.settings.scripted:
                from .demo import ScriptedLLM
                llm = ScriptedLLM(load_scenario(self.settings.fixtures_dir, scenario_name))
            else:
                llm = await self._shared_llm()
            # Real read-only adapters (Prometheus/Loki/Kubernetes/GitHub/AWS/...) are the data sources; replayable
            # fixtures are added only in demo/lab mode.
            llm = meter = MeteredLLM(llm)
            fixture = FixtureProvider.for_scenario(self.settings.fixtures_dir, scenario_name) if scenario_name else None
            registry = build_registry_from_env(self.settings, fixture, extra_providers=[MemoryProvider(self.db, self.settings)] if memory_enabled() else [])
            # Incident memory is not a data source: a run that can only consult past incidents checked nothing.
            if not registry.available_capabilities() - {'history'}:
                # Nothing to investigate with: say so plainly instead of producing a report that checked nothing.
                await self.journal.append(run_id, 'run.no_data_sources', {'hint': 'configure PROMETHEUS_URL, LOKI_URL, KUBE_API_URL, ...'})
                await mark_run_failed(self.db, run_id, 'error', 'no data sources configured')
                return
            gateway = Gateway(registry, llm, self.db, self.settings, journal=self.journal)
            if request.get('_prior') is not None:
                gateway = EvidenceReplayGateway(gateway, request['_prior'])
            tracker = ProgressTracker(self.settings)
            env = AgentEnv(self.db, self.journal, llm, gateway, self.roles, self.settings, run_id, incident_id, request.get('org', self.settings.org), tracker)
            report = await run_watched(run_investigation(env, wrap_untrusted(text), request.get('severity'), request.get('services', [])), db=self.db, settings=self.settings, run_id=run_id, tracker=tracker)
            await self.journal.append(run_id, 'llm.usage', {'input_tokens': meter.usage.input_tokens, 'output_tokens': meter.usage.output_tokens})
            data = report.to_dict()
            data['markdown'] = report.to_markdown()
            if quarantine:
                note = 'Alert text was withheld by the input check (rule ' + quarantine + '); the investigation used only the structured fields.'
                data['security_notes'] = [*(data.get('security_notes') or []), note]
                data['markdown'] += '\n\n## Security notes\n\n- ' + note if '## Security notes' not in data['markdown'] else '\n- ' + note
            if request.get('_previous'):
                data['markdown'] = request['_previous'] + '\n\n## Continuation\n\n' + data['markdown']
            data = redact_obj(data)
            reason = report.unfinished_reason
            # The intended effect kinds commit atomically with the report (outbox intent): a crash after this commit
            # leaves a durable record of what is still owed, which _backfill_effects settles per kind.
            intent = [] if reason else list(self.effect_kinds)
            async with self.db.transaction() as conn:
                row = await conn.fetchrow("UPDATE runs SET status=$2, ended_at=clock_timestamp(), stop_reason=$3 WHERE id=$1 AND status='running' RETURNING id", run_id, 'failed' if reason else 'completed', reason)
                if not row:
                    return
                await conn.execute('UPDATE incidents SET status=$2, unfinished_reason=$3, report=$4, summary=$5, effect_kinds=$6, report_run_id=$7 WHERE id=$1', incident_id, 'unfinished' if reason else 'investigated', reason, data, data['summary'], intent, run_id)
            if intent:
                await self._create_effects(run_id, incident_id, data['summary'], intent)
            if not reason:
                await memory_after_report(self.db, self.settings, incident_id, run_id)   # best-effort, never raises
        except InvestigationStopped:
            pass
        except asyncio.CancelledError:
            await mark_run_failed(self.db, run_id, 'interrupted', 'worker stopped')
        except Exception as exc:
            log.exception('investigation failed run=%s', run_id)
            await self.journal.append(run_id, 'run.error', redact_obj({'error': str(exc)[:500]}))
            await mark_run_failed(self.db, run_id, 'error', str(redact_obj(str(exc)))[:500])

    async def _backfill_effects(self):
        """Outbox settlement: the intended effect kinds commit with the report, the effect rows right after. A crash
        in between (before the first row, or between two of them) leaves intended kinds without a row; each missing
        kind is created here for the run that produced the report. Kinds that were never intended (an MCP-only
        investigation, a pre-intent row with NULL effect_kinds) are never created: fail closed on outward actions.
        Creation is idempotent per delivery id, so concurrent or repeated passes cannot duplicate."""
        parked = [i for i, n in self._backfill_failures.items() if n >= BACKFILL_MAX_FAILURES]
        rows = await self.db.fetch(
            "SELECT * FROM (SELECT i.id, i.summary, i.report_run_id AS run_id, "
            "  ARRAY(SELECT k FROM unnest(i.effect_kinds) AS k WHERE NOT EXISTS ("
            "    SELECT 1 FROM effects e WHERE e.incident_id=i.id AND e.run_id=i.report_run_id AND e.kind=k "
            "    AND coalesce(e.target->>'purpose', '') <> 'demo')) AS missing "
            " FROM incidents i WHERE i.status='investigated' AND i.report_run_id IS NOT NULL "
            " AND cardinality(i.effect_kinds) > 0 AND NOT (i.id = ANY($1::bigint[]))) q "
            "WHERE cardinality(q.missing) > 0 ORDER BY q.id LIMIT 20", parked)
        for r in rows:
            try:
                await self._create_effects(r['run_id'], r['id'], r['summary'] or '', list(r['missing']), raise_errors=True)
                self._backfill_failures.pop(r['id'], None)
            except Exception:
                n = self._backfill_failures[r['id']] = self._backfill_failures.get(r['id'], 0) + 1
                log.exception('effect backfill failed for incident %s (%d/%d)', r['id'], n, BACKFILL_MAX_FAILURES)

    async def _create_effects(self, run_id, incident_id, summary, kinds=EFFECT_KINDS, *, raise_errors=False):
        """Create (and, when policy allows, dispatch) one effect per intended kind. Each kind is independent: a failure
        on one is logged and the others still go out; the backfill settles whatever is left missing."""
        from .slack_app import report_payload
        from .effects.neutralize import ticket_markdown
        failed = None
        for kind in kinds:
            try:
                if kind == 'slack':
                    rp = await report_payload(self, incident_id)   # report text plus Continue / Wrong root cause / Acknowledge buttons
                    payload = {'channel': rp['channel'], 'text': rp['text'], 'blocks': rp['blocks']}
                elif kind == 'ticket_comment':
                    payload = {'repo': 'nightwatch', 'issue': str(incident_id), 'body': ticket_markdown(summary)}
                else:
                    log.warning('unknown effect kind %r for incident %s skipped', kind, incident_id)
                    continue
                effect = await self.effects.create_effect(run_id, kind, {'incident_id': incident_id}, redact_obj(payload), incident_id=incident_id, stable_target=str(incident_id))
                # Outward actions need an explicit grant: automatic only in demo mode or when the operator opts in.
                if self.settings.scripted or os.getenv('EFFECTS_AUTO_AUTHORIZE') == '1':
                    await self.effects.authorize(effect.delivery_id, 'auto-authorize policy')
                    await self.effects.dispatch_effect(effect.delivery_id)
            except Exception as exc:
                failed = exc
                log.exception('effect %s failed for incident %s', kind, incident_id)
        if failed is not None and raise_errors:
            raise failed

    async def continue_incident(self, incident_id):
        async def start(req):
            async with self.db.pool.acquire() as conn:
                request = await build_request(conn, incident_id)
            from .liveness import load_partial_report
            request.update(brief=req.prompt, _prior=req.prior_calls, _previous=await load_partial_report(self.db, incident_id))
            await self.start_run(incident_id, request)
        # Through admission: a continuation is a new paid run and must respect max_concurrent and the rate budgets.
        return await request_continuation(self.db, incident_id, self.settings, start, enforce_budget=True)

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

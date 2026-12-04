"""Stateful deduplication and correlation invariants against the real database."""
import asyncio

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test

from nightwatch.config import Settings
from nightwatch.intake import fingerprint, ingest_alert, normalize


async def test_ingest_state_machine(db):
    loop = asyncio.get_running_loop()

    def sync(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=20)

    class IntakeMachine(RuleBasedStateMachine):
        def __init__(self):
            super().__init__()
            sync(db.reset())
            self.settings = Settings(corr_mode='live', recurrence_mode='off', max_per_window=1000)
            self.sent = []
            self.fingerprints = set()
            self.calls = []
            self.counter = 0

        async def start_run(self, incident_id, request):
            self.calls.append((incident_id, request))

        def send(self, raw):
            n = normalize('test', raw)
            fp = fingerprint(n.source, n.source_alert_id, n.title, n.service, self.settings.org)
            result = sync(ingest_alert(db, self.settings, 'test', raw, start_run=self.start_run))
            assert result.duplicate == (fp in self.fingerprints)
            self.fingerprints.add(fp)
            self.sent.append(raw)

        @rule(title=st.text(alphabet='abc ', min_size=1, max_size=12), service=st.sampled_from(['api', 'db', 'web']))
        def new_alert(self, title, service):
            self.counter += 1
            self.send({'source_alert_id': str(self.counter), 'title': title, 'service': service})

        @rule(index=st.integers(min_value=0, max_value=100))
        def resend(self, index):
            if self.sent:
                before = len(self.calls)
                self.send(self.sent[index % len(self.sent)])
                assert len(self.calls) == before

        @rule(index=st.integers(min_value=0, max_value=100))
        def correlated(self, index):
            if self.sent:
                previous = self.sent[index % len(self.sent)]
                self.counter += 1
                self.send({**previous, 'source_alert_id': str(self.counter)})

        @invariant()
        def database_consistent(self):
            async def check():
                assert await db.fetchval('SELECT count(*) FROM alerts') == len(self.fingerprints)
                assert await db.fetchval('SELECT count(*) FROM alerts WHERE incident_id IS NULL') == 0
                assert await db.fetchval('''SELECT count(*) FROM incidents i WHERE i.alert_count !=
                    (SELECT count(*) FROM alerts a WHERE a.incident_id=i.id)''') == 0
                assert await db.fetchval('''SELECT count(*) FROM incidents i WHERE i.status='merged'
                    AND EXISTS (SELECT 1 FROM runs r WHERE r.incident_id=i.id)''') == 0
            sync(check())

    await asyncio.to_thread(run_state_machine_as_test, IntakeMachine,
                            settings=settings(max_examples=8, stateful_step_count=8, deadline=None))

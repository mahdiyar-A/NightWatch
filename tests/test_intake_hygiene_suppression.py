from datetime import datetime, timedelta, timezone

import pytest

from nightwatch.intake.hygiene import matches, validate_matcher
from nightwatch.intake.normalize import normalize


def test_matcher_and_unsafe_regex():
    alert = normalize('test', {'title': 'error rate', 'service': 'api', 'severity': 'high', 'labels': {'env': 'prod'}})
    assert matches({'service': 'api', 'title_regex': 'error', 'severity_in': ['high'], 'label': {'env': 'prod'}}, alert)
    assert not matches({'label': {'env': 'test'}}, alert)
    with pytest.raises(ValueError):
        validate_matcher({'title_regex': '(a+)+$'})


@pytest.mark.asyncio
async def test_suppressed_alert_is_stored(db):
    from nightwatch.config import Settings
    from nightwatch.intake.ingest import ingest_alert
    now = datetime.now(timezone.utc)
    await db.execute('DELETE FROM silences WHERE org=$1', 'hygiene-test')
    await db.execute('INSERT INTO silences(org, matcher, starts_at, ends_at) VALUES($1,$2,$3,$4)',
                     'hygiene-test', {'service': 'api'}, now - timedelta(minutes=1), now + timedelta(minutes=1))
    async def start(*args):
        raise AssertionError('suppressed alert dispatched')
    result = await ingest_alert(db, Settings(), 'test', {'id': '1', 'service': 'api'}, start_run=start, org='hygiene-test')
    row = await db.fetchrow('SELECT incident_id, correlation FROM alerts WHERE id=$1', result.alert_id)
    assert row['incident_id'] is None
    assert row['correlation']['suppressed'].startswith('silence:')

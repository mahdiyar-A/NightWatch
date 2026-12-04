import json
from datetime import date, timedelta

import pytest

from nightwatch.runbooks import RunbookProvider, RunbookStore


def test_ingestion_chunking_metadata_and_staleness(tmp_path):
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested' / 'guide.md').write_text(
        '---\ntitle: Guide\nservices: [api]\ntags: [memory]\nowner: ops\nlast_reviewed: 2020-01-01\n---\n'
        '# Recovery\n## Inspect\n' + ('memory pressure ' * 200), encoding='utf-8')
    store = RunbookStore(tmp_path)
    results = store.search('memory')
    assert len(results) > 1
    assert all(len(r['snippet']) <= 1200 and 'Recovery' in r['snippet'] for r in results)
    assert results[0]['title'] == 'Guide' and results[0]['stale']
    assert results[0]['last_reviewed'] == '2020-01-01'


def test_ranking_and_freshness(tmp_path):
    today = date.today().isoformat()
    (tmp_path / 'tls.md').write_text(f'---\ntitle: TLS\nlast_reviewed: {today}\n---\n# TLS\ncertificate expired certificate expired', encoding='utf-8')
    (tmp_path / 'other.md').write_text('# Other\nDatabase connection pool exhausted', encoding='utf-8')
    results = RunbookStore(tmp_path).search('certificate expired')
    assert results[0]['id'].startswith('tls#') and not results[0]['stale']
    assert RunbookStore(tmp_path).search('database')[0]['stale']


def test_missing_directory(tmp_path):
    assert RunbookStore(tmp_path / 'missing').search('anything') == []


@pytest.mark.asyncio
async def test_provider_shape(tmp_path):
    (tmp_path / 'a.md').write_text('# Recovery\nRestart the service', encoding='utf-8')
    provider = RunbookProvider(RunbookStore(tmp_path))
    result = await provider.call('runbook_search', {'query': 'restart'}, None)
    payload = json.loads(result.content)
    assert payload['count'] == len(payload['results']) == 1
    assert set(payload['results'][0]) == {'id', 'title', 'snippet', 'score', 'last_reviewed', 'stale'}
    assert provider.tools[0].capability == 'runbooks'

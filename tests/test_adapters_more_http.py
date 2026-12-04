import json
import httpx
import pytest
from nightwatch.adapters.composite import CompositeProvider
from nightwatch.adapters.datadog import DatadogProvider
from nightwatch.adapters.github_issues import GitHubIssuesProvider
from nightwatch.adapters.pagerduty import PagerDutyProvider
from nightwatch.adapters.registry import build_registry_from_env, tool_health
from nightwatch.adapters._common import error, out, spec
from nightwatch.providers.fixtures import FixtureProvider


class Source:
    tools = [spec('ticket_search')]
    def __init__(self, name, fail=False):
        self.name, self.fail = name, fail
    async def call(self, tool, args, ctx):
        return error('failed') if self.fail else out([{'id': self.name}])


@pytest.mark.asyncio
async def test_composite():
    p = CompositeProvider('combined', [Source('one'), Source('two', True)])
    result = await p.call('ticket_search', {}, None)
    data = json.loads(result.content)
    assert data['results'] == [{'id': 'one', 'source': 'one'}]
    assert data['partial_errors'][0]['source'] == 'two'
    assert (await CompositeProvider('bad', [Source('two', True)]).call('ticket_search', {}, None)).is_error


@pytest.mark.asyncio
async def test_http_sources():
    calls = []
    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith('/search'):
            return httpx.Response(200, json={'data': [{'id': 'abc', 'attributes': {'message': 'hello'}}]})
        if request.url.path == '/api/v1/query':
            return httpx.Response(200, json={'series': [{'metric': 'cpu', 'scope': 'x', 'pointlist': [[1, 2]]}]})
        if request.url.path == '/incidents':
            return httpx.Response(200, json={'incidents': [{'id': 'P1'}]})
        if request.url.path.endswith('/notes'):
            return httpx.Response(200, json={'notes': [{'content': 'fixed'}]})
        return httpx.Response(200, json={'items': [{'number': 4}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dd = DatadogProvider('key', 'key', client=client)
        assert (await dd.call('logs_query', {}, None)).is_error
        args = {'service': 'svc', 'start': '2024-01-01T00:00:00Z', 'end': '2024-01-02T00:00:00Z'}
        for tool in ('logs_query', 'metrics_query'):
            one = json.loads((await dd.call(tool, args, None)).content)['results'][0]['id']
            assert one == json.loads((await dd.call(tool, args, None)).content)['results'][0]['id']
        pd = PagerDutyProvider('token', client)
        assert json.loads((await pd.call('ticket_search', {'query': 'x'}, None)).content)['results'][0]['id'] == 'pd-P1'
        gh = GitHubIssuesProvider('token', {'svc': 'org/repo'}, client)
        assert json.loads((await gh.call('ticket_search', {'query': 'x'}, None)).content)['results'][0]['id'] == 'gh-issue-org/repo#4'
    assert set(calls) <= {('POST', '/api/v2/logs/events/search'), ('GET', '/api/v1/query'), ('GET', '/incidents'), ('GET', '/incidents/P1/notes'), ('GET', '/search/issues')}


@pytest.mark.asyncio
async def test_http_error_mapping():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as client:
        result = await PagerDutyProvider('secret', client).call('ticket_search', {'query': 'x'}, None)
        assert result.is_error and 'secret' not in result.content


def test_registry(monkeypatch, tmp_path):
    for key in ('PROMETHEUS_URL', 'LOKI_URL', 'KUBE_API_URL', 'KUBE_TOKEN', 'GITHUB_TOKEN', 'GITHUB_REPOS', 'RUNBOOKS_DIR', 'AWS_REGION', 'DATADOG_API_KEY', 'DATADOG_APP_KEY', 'PAGERDUTY_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('PAGERDUTY_TOKEN', 'token')
    monkeypatch.setenv('GITHUB_TOKEN', 'token')
    monkeypatch.setenv('GITHUB_REPOS', 'svc=org/repo')
    registry = build_registry_from_env(None, FixtureProvider(tmp_path))
    assert set(tool_health(registry)['tickets']) == {'pagerduty', 'github_issues'}
    assert registry.provider_for('logs_query').name == 'fixtures'

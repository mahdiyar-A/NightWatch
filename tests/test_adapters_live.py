import json
import httpx
import pytest
from nightwatch.adapters.prometheus import PrometheusProvider
from nightwatch.adapters.loki import LokiProvider
from nightwatch.adapters.kubernetes import KubernetesProvider
from nightwatch.adapters.github import GitHubProvider
from nightwatch.adapters.registry import build_registry_from_env, tool_health
from nightwatch.providers.fixtures import FixtureProvider
from nightwatch.config import Settings

WINDOW = {'service': 'api', 'start': '2025-01-01T00:00:00Z', 'end': '2025-01-01T01:00:00Z'}

def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))

def body(result):
    return json.loads(result.content)

@pytest.mark.asyncio
async def test_prometheus_retry_window_and_stable_id():
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={'Retry-After': '0'})
        return httpx.Response(200, json={'status':'success','data':{'result':[{'metric':{'__name__':'up','service':'api'},'values':[[1735689600,'1']]}]}})
    async with client(handler) as c:
        p = PrometheusProvider('https://prom', client=c)
        assert (await p.call('metrics_query', {'service':'api'}, None)).is_error
        first = body(await p.call('metrics_query', WINDOW, None))
        second = body(await p.call('metrics_query', WINDOW, None))
        assert first['results'][0]['id'] == second['results'][0]['id']
        assert len(calls) == 3
        assert float(calls[-1].url.params['step']) >= 3600 / 199

@pytest.mark.asyncio
async def test_loki_escaping_and_errors():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'status':'success','data':{'result':[{'stream':{'level':'error'},'values':[['1735689600000000000','oops']]}]}})
    async with client(handler) as c:
        p = LokiProvider('https://loki', client=c)
        assert (await p.call('logs_query', {}, None)).is_error
        result = body(await p.call('logs_query', {**WINDOW, 'query':'a"} | drop'}, None))
        assert result['count'] == 1
        assert 'a\\"}' in requests[0].url.params['query']
    async with client(lambda request: httpx.Response(403)) as c:
        result = await LokiProvider('https://loki', client=c).call('logs_query', WINDOW, None)
        assert result.is_error and '403' in body(result)['error']

@pytest.mark.asyncio
async def test_kubernetes_refusal_and_redaction():
    def handler(request):
        return httpx.Response(200, json={'items':[{'metadata':{'name':'cfg','namespace':'default'},'data':{'password':'bad'},'binaryData':{'x':'bad'},'spec':{'containers':[{'env':[{'name':'API_TOKEN','value':'bad'}]}]}}]})
    async with client(handler) as c:
        p = KubernetesProvider('https://cluster', 'token', client=c)
        assert (await p.call('k8s_get', {'kind':'secret'}, None)).refused
        result = await p.call('k8s_get', {'kind':'configmap'}, None)
        assert 'bad' not in result.content
        assert body(result)['results'][0]['id'] == 'k8s-configmap-cfg'

@pytest.mark.asyncio
async def test_github_merge_is_not_deployed():
    def handler(request):
        path = request.url.path
        if path.endswith('/commits'):
            return httpx.Response(200, json=[{'sha':'abcdef123','commit':{'author':{'name':'A','date':'2025-01-01T00:10:00Z'},'message':'change'}}])
        if path.endswith('/pulls'):
            return httpx.Response(200, json=[{'merged_at':'2025-01-01T00:20:00Z','merge_commit_sha':'abcdef123','user':{'login':'A'},'title':'merged'}])
        if path.endswith('/actions/runs'):
            return httpx.Response(200, json={'workflow_runs':[{'id':42,'created_at':'2025-01-01T00:30:00Z','head_sha':'abcdef123','conclusion':'success','name':'deploy'}]})
        return httpx.Response(200, json=[])
    async with client(handler) as c:
        rows = body(await GitHubProvider('token', {'api':'owner/repo'}, client=c).call('deploy_history', WINDOW, None))['results']
        assert next(r for r in rows if r['kind'] == 'merge')['deployed'] is False
        assert next(r for r in rows if r['kind'] == 'workflow')['deployed'] is True


def test_registry_fallback(monkeypatch, tmp_path):
    for key in ('PROMETHEUS_URL','LOKI_URL','KUBE_API_URL','KUBE_TOKEN','GITHUB_TOKEN','GITHUB_REPOS'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('PROMETHEUS_URL', 'https://prom')
    fixture = FixtureProvider(tmp_path)
    registry = build_registry_from_env(Settings(), fixture)
    assert registry.provider_for('logs_query') is fixture
    assert registry.provider_for('metrics_query') is not fixture
    assert tool_health(registry)['metrics'] == 'live'
    assert tool_health(registry)['logs'] == 'fixture'

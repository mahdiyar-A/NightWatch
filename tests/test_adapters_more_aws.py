import json
from datetime import datetime, timezone
import pytest
boto3 = pytest.importorskip('boto3')
from botocore.stub import Stubber
from nightwatch.adapters.aws import AwsProvider


@pytest.mark.asyncio
async def test_aws_logs_stubber(monkeypatch):
    monkeypatch.setenv('AWS_LOG_GROUPS', 'svc=/aws/ecs/svc')
    session = boto3.Session(aws_access_key_id='fake', aws_secret_access_key='fake', region_name='us-east-1')
    client = session.client('logs')
    stub = Stubber(client)
    args = {'service': 'svc', 'start': '2024-01-01T00:00:00Z', 'end': '2024-01-02T00:00:00Z'}
    params = {'logGroupName': '/aws/ecs/svc', 'startTime': 1704067200000, 'endTime': 1704153600000, 'limit': 200}
    response = {'events': [{'logStreamName': 'stream', 'timestamp': 1704067200000, 'message': 'error', 'ingestionTime': 1704067200000, 'eventId': 'event'}]}
    stub.add_response('filter_log_events', response, params)
    stub.add_response('filter_log_events', response, params)
    class Session:
        def client(self, service, region_name):
            assert service == 'logs'
            return client
    with stub:
        provider = AwsProvider('us-east-1', Session())
        assert (await provider.call('logs_query', {}, None)).is_error
        first = await provider.call('logs_query', args, None)
        second = await provider.call('logs_query', args, None)
        assert json.loads(first.content)['results'][0]['id'].startswith('cw-log-')
        assert first.content == second.content
        stub.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_aws_errors_are_results(monkeypatch):
    monkeypatch.delenv('AWS_LOG_GROUPS', raising=False)
    provider = AwsProvider('us-east-1', object())
    args = {'service': 'svc', 'start': '2024-01-01T00:00:00Z', 'end': '2024-01-02T00:00:00Z'}
    assert (await provider.call('logs_query', args, None)).is_error
    assert (await provider.call('deploy_history', args, None)).is_error

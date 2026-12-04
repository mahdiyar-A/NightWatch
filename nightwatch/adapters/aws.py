import asyncio
import json
import os
from datetime import datetime, timezone
from ._common import digest, error, out, spec, window


def _mapping(value):
    # Values may be JSON objects or comma-separated service=value pairs.
    if value.strip().startswith('{'):
        return json.loads(value)
    return dict(part.strip().split('=', 1) for part in value.split(',') if '=' in part)


class AwsProvider:
    name = 'aws'
    tools = [spec('logs_query'), spec('metrics_query'), spec('deploy_history')]

    def __init__(self, region, session=None):
        self.region, self.session = region, session

    async def call(self, tool, args, ctx):
        if tool not in {s.name for s in self.tools}:
            return error('unknown tool')
        try:
            start, end = window(args)
            return await asyncio.to_thread(self._query, tool, args, start, end)
        except Exception as exc:
            msg = str(exc)
            if isinstance(exc, ValueError) and (msg.startswith('time window') or msg.startswith('`end`') or msg.startswith('service mapping')):
                return error(msg)
            return error(f'{type(exc).__name__}: data source request failed')

    def _query(self, tool, args, start, end):
        if self.session is None:
            import boto3
            session = boto3.Session(region_name=self.region)
        else:
            session = self.session
        service = args['service']
        if tool == 'logs_query':
            group = _mapping(os.getenv('AWS_LOG_GROUPS', '')).get(service)
            if not group:
                raise ValueError('service mapping missing for logs')
            client = session.client('logs', region_name=self.region)
            params = {'logGroupName': group, 'startTime': int(start.timestamp() * 1000), 'endTime': int(end.timestamp() * 1000), 'limit': 200}
            data = client.filter_log_events(**params)
            rows = []
            for event in data.get('events', []):
                message = event.get('message', '')
                if args.get('query') and args['query'].lower() not in message.lower():
                    continue
                if args.get('level') and args['level'].lower() not in message.lower():
                    continue
                rows.append({'id': 'cw-log-' + digest([group, event.get('eventId') or event]), 'ts': datetime.fromtimestamp(event['timestamp'] / 1000, timezone.utc).isoformat(), 'service': service, 'message': message})
            return out(rows, truncated=bool(data.get('nextToken')))
        if tool == 'metrics_query':
            mapping = _mapping(os.getenv('AWS_METRIC_DIMENSIONS', '')).get(service)
            if isinstance(mapping, str):
                # svc=Namespace:DimensionName:DimensionValue
                parts = mapping.split(':', 2)
                mapping = {'namespace': parts[0], 'dimensions': [{'Name': parts[1], 'Value': parts[2]}]} if len(parts) == 3 else None
            if not isinstance(mapping, dict) or not mapping.get('namespace') or not mapping.get('dimensions'):
                raise ValueError('service mapping missing for metrics')
            client = session.client('cloudwatch', region_name=self.region)
            dimensions = mapping['dimensions']
            if isinstance(dimensions, dict):
                dimensions = [{'Name': k, 'Value': v} for k, v in dimensions.items()]
            found = client.list_metrics(Namespace=mapping['namespace'], Dimensions=dimensions)
            metrics = [m for m in found.get('Metrics', []) if not args.get('metric') or args['metric'] in m['MetricName']][:100]
            if not metrics:
                return out([])
            queries = [{'Id': f'm{i}', 'MetricStat': {'Metric': m, 'Period': max(60, int((end-start).total_seconds()/200/60+1)*60), 'Stat': 'Average'}, 'ReturnData': True} for i, m in enumerate(metrics)]
            data = client.get_metric_data(MetricDataQueries=queries, StartTime=start, EndTime=end)
            rows = []
            for item in data.get('MetricDataResults', []):
                idx = int(item['Id'][1:])
                metric = metrics[idx]
                rows.append({'id': 'cw-metric-' + digest(metric), 'metric': metric['MetricName'], 'service': service, 'points': [{'ts': ts, 'value': val} for ts, val in zip(item.get('Timestamps', []), item.get('Values', []))]})
            return out(rows, truncated=bool(found.get('NextToken') or data.get('NextToken')))
        client = session.client('cloudtrail', region_name=self.region)
        rows = []
        for event_name in ('UpdateService', 'RegisterTaskDefinition', 'UpdateFunctionCode', 'CreateDeployment'):
            data = client.lookup_events(LookupAttributes=[{'AttributeKey': 'EventName', 'AttributeValue': event_name}], StartTime=start, EndTime=end, MaxResults=50)
            for event in data.get('Events', []):
                # CloudTrail lacks a service-name filter; retain only events referencing it.
                if service.lower() not in json.dumps(event, default=str).lower():
                    continue
                rows.append({'id': 'ct-' + event['EventId'], 'service': service, 'ts': event.get('EventTime'), 'kind': 'deploy', 'summary': event_name, 'author': event.get('Username', ''), 'deployed': event_name != 'RegisterTaskDefinition'})
        return out(rows)

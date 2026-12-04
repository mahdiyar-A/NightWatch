from datetime import datetime, timezone
from ._common import Provider, digest, out, spec, window


class DatadogProvider(Provider):
    name = 'datadog'
    tools = [spec('logs_query'), spec('metrics_query')]

    def __init__(self, api_key, app_key, site='datadoghq.com', client=None):
        self.api_key, self.app_key, self.site, self.client = api_key, app_key, site, client

    async def call(self, tool, args, ctx):
        if tool not in ('logs_query', 'metrics_query'):
            from ._common import error
            return error('unknown tool')
        try:
            return await self.execute_tool(tool, args)
        except Exception as exc:
            from ._common import error
            message = str(exc)
            if isinstance(exc, ValueError) and (message.startswith('HTTP ') or message.startswith('time window') or message.startswith('`end`')):
                return error(message)
            return error(f'{type(exc).__name__}: data source request failed')

    async def execute_tool(self, tool, args):
        import httpx
        import json
        start, end = window(args)
        headers = {'DD-API-KEY': self.api_key, 'DD-APPLICATION-KEY': self.app_key}
        client = self.client or httpx.AsyncClient()
        try:
            if tool == 'logs_query':
                # JSON-quoted terms prevent callers from injecting search operators.
                terms = ['service:' + json.dumps(str(args['service']))]
                if args.get('query'):
                    terms.append(json.dumps(str(args['query'])))
                if args.get('level'):
                    terms.append('status:' + json.dumps(str(args['level'])))
                response = await client.post('https://api.' + self.site + '/api/v2/logs/events/search', headers=headers, json={'filter': {'from': start.isoformat(), 'to': end.isoformat(), 'query': ' '.join(terms)}, 'page': {'limit': 200}}, timeout=self.tools[0].timeout_s)
            else:
                metric = args.get('metric') or '*'
                # Restrict query input to metric and tag characters.
                import re
                if not re.fullmatch(r'[\w.\-*]+', metric) or not re.fullmatch(r'[\w.\-]+', args['service']):
                    raise ValueError('invalid metric or service')
                response = await client.get('https://api.' + self.site + '/api/v1/query', headers=headers, params={'from': int(start.timestamp()), 'to': int(end.timestamp()), 'query': f'{metric}{{service:{args["service"]}}}'}, timeout=self.tools[1].timeout_s)
            if response.is_error:
                raise ValueError(f'HTTP {response.status_code}')
            data = response.json()
        finally:
            if self.client is None:
                await client.aclose()
        if tool == 'logs_query':
            rows = []
            for item in data.get('data', []):
                attrs = item.get('attributes', {})
                rows.append({'id': 'dd-log-' + str(item.get('id') or digest(item)), 'ts': attrs.get('timestamp'), 'service': args['service'], 'level': attrs.get('status', ''), 'message': attrs.get('message', '')})
        else:
            rows = [{'id': 'dd-metric-' + digest([item.get('metric'), item.get('scope'), item.get('tag_set')]), 'metric': item.get('metric', ''), 'service': args['service'], 'points': [{'ts': datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(), 'value': value} for ts, value in item.get('pointlist', [])]} for item in data.get('series', [])]
        return out(rows)

import re
from datetime import datetime, timezone
from ._common import Provider, digest, out, quote, spec, window


class LokiProvider(Provider):
    name = 'loki'
    tools = [spec('logs_query')]

    def __init__(self, base_url, service_label='service', token=None, client=None):
        if not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_]*', service_label):
            raise ValueError('invalid service label')
        self.base_url, self.service_label, self.token, self.client = base_url.rstrip('/'), service_label, token, client

    async def execute(self, args):
        start, end = window(args)
        query = '{%s=%s}' % (self.service_label, quote(args['service']))
        if args.get('query'):
            query += ' |= ' + quote(args['query'])
        if args.get('level'):
            query += ' | level = ' + quote(args['level'])
        data = await self.get(self.base_url + '/loki/api/v1/query_range', params={'query': query, 'start': str(int(start.timestamp()*1_000_000_000)), 'end': str(int(end.timestamp()*1_000_000_000)), 'limit': 200}, headers={'Authorization': 'Bearer ' + self.token} if self.token else {})
        if data.get('status') != 'success':
            raise ValueError('upstream query failed')
        rows = []
        for stream in data['data']['result']:
            for ts, message in stream.get('values', []):
                rows.append({'id': 'loki-' + digest([stream.get('stream', {}), ts, message]), 'ts': datetime.fromtimestamp(int(ts)/1e9, timezone.utc).isoformat(), 'service': args['service'], 'level': stream.get('stream', {}).get('level', ''), 'message': message})
        return out(rows[:200], truncated=len(rows) > 200)

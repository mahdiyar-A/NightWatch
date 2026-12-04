import math
import re
from datetime import datetime, timezone
from ._common import Provider, digest, out, quote, spec, window


class PrometheusProvider(Provider):
    name = 'prometheus'
    tools = [spec('metrics_query')]

    def __init__(self, base_url, service_label='service', token=None, client=None):
        if not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_]*', service_label):
            raise ValueError('invalid service label')
        self.base_url, self.service_label, self.token, self.client = base_url.rstrip('/'), service_label, token, client

    async def execute(self, args):
        start, end = window(args)
        selector = '{%s=%s}' % (self.service_label, quote(args['service']))
        metric = args.get('metric')
        if metric:
            # Match metric names as literal text, not executable PromQL.
            selector = '{%s=%s,__name__=~%s}' % (self.service_label, quote(args['service']), quote('.*' + re.escape(metric) + '.*'))
        data = await self.get(self.base_url + '/api/v1/query_range', params={'query': selector, 'start': start.timestamp(), 'end': end.timestamp(), 'step': max(1, math.ceil((end-start).total_seconds()/199))}, headers={'Authorization': 'Bearer ' + self.token} if self.token else {})
        if data.get('status') != 'success':
            raise ValueError('upstream query failed')
        rows = []
        for item in data['data']['result']:
            labels = item.get('metric', {})
            points = [{'ts': datetime.fromtimestamp(float(ts), timezone.utc).isoformat(), 'value': value} for ts, value in item.get('values', [])]
            rows.append({'id': 'prom-' + digest(labels), 'metric': labels.get('__name__', ''), 'service': args['service'], 'points': points})
        return out(rows)

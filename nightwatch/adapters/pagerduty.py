from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from ._common import Provider, out, spec


class PagerDutyProvider(Provider):
    name = 'pagerduty'
    tools = [spec('ticket_search')]

    def __init__(self, token, client=None):
        self.token, self.client = token, client

    async def execute(self, args):
        headers = {'Authorization': 'Token token=' + self.token, 'Accept': 'application/vnd.pagerduty+json;version=2'}
        base = 'https://api.pagerduty.com'
        data = await self.get(base + '/incidents', headers=headers, params={'query': args['query'], 'since': (datetime.now(timezone.utc) - timedelta(days=365)).isoformat(), 'statuses[]': 'resolved', 'limit': 100})
        rows = []
        for item in data.get('incidents', []):
            identifier = str(item['id'])
            notes = await self.get(base + '/incidents/' + quote(identifier, safe='') + '/notes', headers=headers)
            rows.append({'id': 'pd-' + identifier, 'title': item.get('title', ''), 'body': item.get('description', ''), 'ts': item.get('created_at'), 'resolution': '\n'.join(str(n.get('content', '')) for n in notes.get('notes', []))})
        return out(rows)

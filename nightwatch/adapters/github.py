from urllib.parse import quote
from nightwatch.providers.fixtures import parse_ts
from ._common import Provider, error, out, spec, window


class GitHubProvider(Provider):
    name = 'github'
    tools = [spec('deploy_history')]

    def __init__(self, token, repos, client=None):
        self.token, self.repos, self.client = token, repos, client

    async def execute(self, args):
        start, end = window(args)
        service = args['service']
        repo = self.repos.get(service, '')
        parts = repo.split('/')
        if len(parts) != 2 or not all(parts):
            return error('service repository is not configured')
        base = 'https://api.github.com/repos/' + '/'.join(quote(p, safe='') for p in parts)
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json'}
        async def fetch(path, params=None):
            return await self.get(base + path, headers=headers, params=params)
        commits = await fetch('/commits', {'since': start.isoformat(), 'until': end.isoformat(), 'per_page': 100})
        pulls = await fetch('/pulls', {'state': 'closed', 'sort': 'updated', 'direction': 'desc', 'per_page': 100})
        runs = await fetch('/actions/runs', {'created': start.isoformat() + '..' + end.isoformat(), 'per_page': 100})
        deployments = await fetch('/deployments', {'per_page': 100})
        rows = []
        def add(identifier, ts, kind, sha, author, summary, deployed):
            date = parse_ts(ts)
            if date and start <= date <= end:
                rows.append({'id': 'gh-' + str(identifier), 'service': service, 'ts': ts, 'kind': kind, 'sha': sha, 'author': author, 'summary': summary, 'deployed': deployed})
        for item in commits:
            sha = item.get('sha', '')
            commit = item.get('commit', {})
            author = commit.get('author') or {}
            add(sha[:7], author.get('date'), 'commit', sha, author.get('name', ''), commit.get('message', ''), False)
        for item in pulls:
            sha = item.get('merge_commit_sha') or ''
            if item.get('merged_at'):
                add(sha[:7] or str(item.get('number')), item['merged_at'], 'merge', sha, (item.get('user') or {}).get('login', ''), item.get('title', ''), False)
        for item in runs.get('workflow_runs', []):
            add(item.get('id'), item.get('created_at'), 'workflow', item.get('head_sha', ''), (item.get('actor') or {}).get('login', ''), item.get('name', ''), item.get('conclusion') == 'success')
        for item in deployments:
            statuses = await fetch('/deployments/' + quote(str(item['id']), safe='') + '/statuses', {'per_page': 100})
            for status in statuses:
                if status.get('state') == 'success':
                    add(item['id'], status.get('created_at'), 'deploy', item.get('sha', ''), (item.get('creator') or {}).get('login', ''), item.get('description') or item.get('environment', ''), True)
                    break
        return out(rows)


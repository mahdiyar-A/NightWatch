from ._common import Provider, out, spec


class GitHubIssuesProvider(Provider):
    name = 'github_issues'
    tools = [spec('ticket_search')]

    def __init__(self, token, repos, client=None):
        self.token, self.repos, self.client = token, repos, client

    async def execute(self, args):
        import re
        repos = self.repos.values() if isinstance(self.repos, dict) else self.repos
        repos = sorted({r for r in repos if re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', r)})
        if not repos:
            raise ValueError('no repositories configured')
        # Search each repository separately to avoid query syntax broadening the scope.
        rows = []
        for repo in repos:
            query = ' '.join('"' + term.replace('"', '') + '"' for term in str(args['query']).split())
            data = await self.get('https://api.github.com/search/issues', headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json'}, params={'q': query + ' repo:' + repo, 'per_page': 100})
            for item in data.get('items', []):
                rows.append({'id': f'gh-issue-{repo}#{item["number"]}', 'title': item.get('title', ''), 'body': item.get('body') or '', 'ts': item.get('created_at'), 'resolution': item.get('state', '')})
        return out(rows)

import asyncio
import json
from ._common import error, out


class CompositeProvider:
    def __init__(self, name, providers):
        self.name, self.providers = name, list(providers)
        self.tools = []
        for provider in self.providers:
            for item in provider.tools:
                if not any(s.name == item.name for s in self.tools):
                    self.tools.append(item)

    async def call(self, tool, args, ctx):
        members = [(p, next((s for s in p.tools if s.name == tool), None)) for p in self.providers]
        members = [(p, s) for p, s in members if s is not None]
        if not members:
            return error('unknown tool')

        async def invoke(provider, item):
            try:
                result = await asyncio.wait_for(provider.call(tool, args, ctx), timeout=item.timeout_s)
                if result.is_error:
                    return None, {'source': provider.name, 'error': result.content}
                data = json.loads(result.content)
                if not isinstance(data.get('results'), list):
                    raise ValueError('invalid result')
                return [dict(row, source=provider.name) for row in data['results']], None
            except Exception:
                return None, {'source': provider.name, 'error': 'source request failed'}

        responses = await asyncio.gather(*(invoke(p, s) for p, s in members))
        failures = [failure for _, failure in responses if failure is not None]
        if len(failures) == len(members):
            return error('all sources failed: ' + json.dumps(failures))
        rows = [row for result, _ in responses if result is not None for row in result]
        return out(rows, **({'partial_errors': failures} if failures else {}))

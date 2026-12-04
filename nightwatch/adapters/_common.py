from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import httpx
from nightwatch.providers.fixtures import FIXTURE_TOOLS, parse_ts
from nightwatch.providers.base import ToolResult


def spec(name):
    return next(s for s in FIXTURE_TOOLS if s.name == name)


def out(rows, **extra):
    return ToolResult(json.dumps({'count': len(rows), 'results': rows, **extra}, default=str))


def error(message, refused=False):
    return ToolResult(json.dumps({'success': False, 'error': message}), is_error=True, refused=refused)


def window(args):
    start, end = parse_ts(args.get('start')), parse_ts(args.get('end'))
    if start is None or end is None:
        raise ValueError('time window required: pass ISO-8601 `start` and `end`')
    if end < start:
        raise ValueError('`end` is before `start`')
    return start, end


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()[:16]


def quote(value):
    return json.dumps(str(value), ensure_ascii=True)


def retry_delay(value):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


class Provider:
    async def get(self, url, **kwargs):
        # The injected client remains owned by the caller.
        client = self.client or httpx.AsyncClient(verify=getattr(self, 'verify', True))
        try:
            for attempt in range(3):
                response = await client.get(url, timeout=self.tools[0].timeout_s, **kwargs)
                if response.status_code != 429 and response.status_code < 500:
                    break
                if attempt < 2:
                    await asyncio.sleep(retry_delay(response.headers.get('Retry-After')))
            if response.is_error:
                raise ValueError(f'HTTP {response.status_code}')
            return response.json()
        finally:
            if self.client is None:
                await client.aclose()

    async def call(self, tool, args, ctx):
        if tool != self.tools[0].name:
            return error('unknown tool')
        try:
            return await self.execute(args)
        except Exception as exc:
            # Do not include transport exceptions: URLs or headers can contain credentials.
            if isinstance(exc, ValueError) and (str(exc).startswith('HTTP ') or str(exc).startswith('time window') or str(exc).startswith('`end`')):
                return error(str(exc))
            return error(f'{type(exc).__name__}: data source request failed')

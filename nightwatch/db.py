"""Postgres access: one asyncpg pool plus tiny helpers.

JSON columns are exchanged as Python objects (codec registered per connection), so
callers never json.dumps by hand. Sync access for the heartbeat thread lives in
`sync_connect` (psycopg), deliberately separate from the event loop.
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from importlib import resources
from typing import Any, AsyncIterator

import asyncpg

log = logging.getLogger("nightwatch.db")


async def _init_conn(conn: asyncpg.Connection) -> None:
    for t in ("json", "jsonb"):
        await conn.set_type_codec(t, encoder=lambda v: json.dumps(v, default=str),
                                  decoder=json.loads, schema="pg_catalog")


class Database:
    def __init__(self, pool: asyncpg.Pool, url: str):
        self.pool = pool
        self.url = url

    @classmethod
    async def connect(cls, url: str, min_size: int = 2, max_size: int = 20) -> "Database":
        pool = await asyncpg.create_pool(url, min_size=min_size, max_size=max_size, init=_init_conn)
        return cls(pool, url)

    async def close(self) -> None:
        await self.pool.close()

    async def migrate(self) -> None:
        sql = resources.files("nightwatch").joinpath("schema.sql").read_text(encoding="utf-8")
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(727274)")  # serialize concurrent migrators
                await c.execute(sql)

    async def reset(self) -> None:
        """Test helper: wipe all data but keep the schema."""
        async with self.pool.acquire() as c:
            await c.execute("""
                TRUNCATE alerts, incidents, runs, findings, tool_calls, tool_cache, effects,
                         blobs, policy_rules RESTART IDENTITY CASCADE;
                ALTER TABLE run_events DISABLE TRIGGER run_events_no_update;
                TRUNCATE run_events RESTART IDENTITY;
                ALTER TABLE run_events ENABLE TRIGGER run_events_no_update;""")

    # --- thin wrappers ---
    async def fetch(self, q: str, *a: Any) -> list[asyncpg.Record]:
        async with self.pool.acquire() as c:
            return await c.fetch(q, *a)

    async def fetchrow(self, q: str, *a: Any) -> asyncpg.Record | None:
        async with self.pool.acquire() as c:
            return await c.fetchrow(q, *a)

    async def fetchval(self, q: str, *a: Any) -> Any:
        async with self.pool.acquire() as c:
            return await c.fetchval(q, *a)

    async def execute(self, q: str, *a: Any) -> str:
        async with self.pool.acquire() as c:
            return await c.execute(q, *a)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as c:
            async with c.transaction():
                yield c

    async def store_blob(self, uri: str, body: str) -> str:
        await self.execute(
            "INSERT INTO blobs(uri, body) VALUES($1,$2) ON CONFLICT (uri) DO UPDATE SET body=EXCLUDED.body",
            uri, body)
        return uri

    async def load_blob(self, uri: str) -> str | None:
        return await self.fetchval("SELECT body FROM blobs WHERE uri=$1", uri)


def sync_connect(url: str):
    """Blocking psycopg connection for threads that must not depend on the event loop."""
    import psycopg
    return psycopg.connect(url, autocommit=True)

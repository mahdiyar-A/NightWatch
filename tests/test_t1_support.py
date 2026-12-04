"""Private database for the P1/P2 suites.

Several suites share the dev Postgres cluster and the shared `db` fixture truncates every table
between tests, so a long-running flood test would see its rows wiped by a neighbour. Importing
`db` from here shadows the shared fixture with one bound to a database that only this test
process uses (created on demand, one per test module, dropped at the end).
"""
from __future__ import annotations

import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest_asyncio

from nightwatch import metrics
from nightwatch.config import Settings, set_settings
from nightwatch.db import Database


def _with_db(url: str, name: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "/" + name, p.query, p.fragment))


@pytest_asyncio.fixture(scope="session")
async def _p12_db(database_url):
    name = f"nw_p12_{uuid.uuid4().hex[:12]}"   # one per importing module: no clashes
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    db = await Database.connect(_with_db(database_url, name), max_size=30)
    await db.migrate()
    yield db
    await db.close()
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
    except Exception:  # noqa: BLE001 - best effort cleanup
        pass
    finally:
        await admin.close()


@pytest_asyncio.fixture
async def db(_p12_db):
    await _p12_db.reset()
    metrics.reset()
    set_settings(Settings())
    yield _p12_db
    set_settings(None)

"""Shared fixtures. Tests run against a real Postgres (private dev cluster unless DATABASE_URL is set)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nightwatch import metrics  # noqa: E402
from nightwatch.config import Settings, set_settings  # noqa: E402
from nightwatch.db import Database  # noqa: E402
from nightwatch.devdb import ensure_dev_postgres  # noqa: E402
from nightwatch.journal import Journal  # noqa: E402

FIXTURES = ROOT / "fixtures"


@pytest.fixture(scope="session")
def database_url() -> str:
    return ensure_dev_postgres()


@pytest_asyncio.fixture(scope="session")
async def _db_session(database_url):
    db = await Database.connect(database_url, max_size=30)
    await db.migrate()
    yield db
    await db.close()


@pytest_asyncio.fixture
async def db(_db_session):
    """Clean database per test."""
    await _db_session.reset()
    metrics.reset()
    set_settings(Settings())
    yield _db_session
    set_settings(None)


@pytest.fixture
def journal(db):
    return Journal(db)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES

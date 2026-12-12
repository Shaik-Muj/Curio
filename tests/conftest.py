"""Shared fixtures.

DB tests use TEST_DATABASE_URL (a separate `*_test` database on the compose Postgres). The
database is dropped and rebuilt from migrations once per session (upgrade -> downgrade ->
upgrade, so downgrades are exercised too) and truncated before each DB test.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.api import create_app
from backlog_brain.config import PROJECT_ROOT, Settings, get_settings
from backlog_brain.db import make_engine, make_session_factory

FIXTURES = Path(__file__).parent / "fixtures"
TABLES = "items, entities, embeddings, clusters, cluster_members, briefs, events, jobs, llm_cache"


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture(scope="session")
def db_url() -> str:
    raw = get_settings().test_database_url
    if not raw:
        pytest.skip("TEST_DATABASE_URL is not set (copy .env.example to .env)")
    url = make_url(raw)
    if not (url.database or "").endswith("_test"):
        pytest.fail(
            f"TEST_DATABASE_URL must name a *_test database (it is dropped!): {url.database}"
        )

    admin = make_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    except OperationalError as exc:
        pytest.skip(
            f"Postgres not reachable at {url.render_as_string(hide_password=True)}; "
            f"run `docker compose up -d` ({exc.orig})"
        )
    finally:
        admin.dispose()

    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = raw
    config.attributes["skip_logging_config"] = True
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    return raw


@pytest.fixture(scope="session")
def db_engine(db_url: str) -> Iterator[Engine]:
    engine = make_engine(db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def db(db_engine: Engine) -> Engine:
    """Empty database for this test."""
    with db_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))
    return db_engine


@pytest.fixture
def session_factory(db: Engine) -> sessionmaker[Session]:
    return make_session_factory(db)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """A session whose transaction is committed at the end of the test (if it passed)."""
    with session_factory.begin() as s:
        yield s


LOCAL = "http://127.0.0.1"  # the API only answers to local host names


@pytest.fixture
def client(db: Engine, db_url: str) -> Iterator[TestClient]:
    with TestClient(create_app(Settings(database_url=db_url)), base_url=LOCAL) as c:
        yield c


def scalar(engine: Engine, sql: str, **params: object) -> object:
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()

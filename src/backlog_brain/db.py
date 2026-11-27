"""Engine and session factory.

Usage: `with session_factory.begin() as session: ...` commits on success and rolls back on error.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, set | frozenset | tuple):
        return list(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def json_dumps(value: Any) -> str:
    """JSON serializer for JSONB columns: understands datetimes, paths and sets."""
    return json.dumps(value, default=_json_default, ensure_ascii=False)


CONNECT_TIMEOUT_SECONDS = 10


def make_engine(url: str | URL, **kwargs: Any) -> Engine:
    # Fail fast instead of hanging forever when the database is unreachable.
    kwargs.setdefault("connect_args", {}).setdefault("connect_timeout", CONNECT_TIMEOUT_SECONDS)
    return create_engine(url, pool_pre_ping=True, json_serializer=json_dumps, **kwargs)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)

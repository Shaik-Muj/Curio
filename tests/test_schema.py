"""The migrated schema matches the ORM models, and DB-level guarantees hold."""

from __future__ import annotations

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from backlog_brain.models import Base, include_in_autogenerate

pytestmark = pytest.mark.db


def test_models_match_migrations(db: Engine) -> None:
    with db.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"compare_type": True, "include_object": include_in_autogenerate}
        )
        diff = compare_metadata(context, Base.metadata)
    assert diff == []


def test_ann_index_for_the_default_embedding_model(db: Engine) -> None:
    with db.connect() as conn:
        indexdef = conn.execute(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_embeddings_bge_small_hnsw'")
        ).scalar()
    assert indexdef is not None
    assert "hnsw" in indexdef
    assert "vector(384)" in indexdef
    assert "BAAI/bge-small-en-v1.5" in indexdef


def test_events_are_append_only(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("INSERT INTO events (type, actor) VALUES ('captured', 'test')"))
    for statement in ("UPDATE events SET actor = 'x'", "DELETE FROM events"):
        with pytest.raises(DBAPIError, match="append-only"), db.begin() as conn:
            conn.execute(text(statement))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO entities (canonical_url) VALUES ('a'); "
        "INSERT INTO items (source, url, canonical_url, entity_id) VALUES ('pocket', 'a', 'a', 1)",
        "INSERT INTO entities (canonical_url) VALUES ('a'); "
        "INSERT INTO items (source, url, canonical_url, entity_id, status) "
        "VALUES ('manual', 'a', 'a', 1, 'deleted')",
        "INSERT INTO jobs (kind, status) VALUES ('enrich', 'paused')",
        "INSERT INTO entities (canonical_url) VALUES ('a'); "
        "UPDATE entities SET merged_into_id = id",
    ],
)
def test_check_constraints(db: Engine, statement: str) -> None:
    *setup, violation = statement.split("; ")
    with db.connect() as conn:
        for part in setup:
            conn.execute(text(part))
        with pytest.raises(IntegrityError):
            conn.execute(text(violation))
        conn.rollback()


def test_embeddings_accept_any_dimension_but_must_match_dim(db: Engine) -> None:
    with db.begin() as conn:
        conn.execute(text("INSERT INTO entities (canonical_url) VALUES ('a')"))
        conn.execute(
            text("INSERT INTO embeddings (entity_id, model, dim, vector) VALUES "
                 "(1, 'small', 3, '[1,2,3]'), (1, 'other', 4, '[1,2,3,4]')")
        )  # fmt: skip
    with pytest.raises(IntegrityError), db.begin() as conn:
        conn.execute(
            text("INSERT INTO embeddings (entity_id, model, dim, vector) VALUES "
                 "(1, 'bad', 5, '[1,2,3]')")
        )  # fmt: skip

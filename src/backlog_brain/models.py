"""SQLAlchemy ORM models. See docs/SPEC.md §4 for the rationale behind every table.

The schema itself is created by the hand-written Alembic migrations in `migrations/`;
`tests/test_schema.py` fails if these models and the migrated database drift apart.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Source(StrEnum):
    CLAUDE = "claude"
    X = "x"
    YOUTUBE = "youtube"
    CHROME = "chrome"
    MANUAL = "manual"


class ItemStatus(StrEnum):
    SAVED = "saved"
    TRIAGED = "triaged"
    CONSUMED = "consumed"
    ARCHIVED = "archived"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _one_of(column: str, values: Iterable[str]) -> str:
    return f"{column} IN ({', '.join(repr(str(v)) for v in values)})"


TZ = DateTime(timezone=True)


def include_in_autogenerate(obj: Any, name: str | None, type_: str, *_: Any) -> bool:
    """Alembic `include_object` hook. Per-model ANN indexes on embeddings (e.g.
    ix_embeddings_bge_small_hnsw) are expression indexes that exist only in migrations."""
    return not (
        type_ == "index" and name and name.startswith("ix_embeddings_") and name.endswith("_hnsw")
    )


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Entity(Base):
    """The canonical *thing* (paper, video, article, chat). Many items may point here."""

    __tablename__ = "entities"
    __table_args__ = (
        CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id", name="not_merged_into_self"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    canonical_url: Mapped[str | None] = mapped_column(Text, unique=True)
    title: Mapped[str | None] = mapped_column(Text)
    # Set when the librarian merges this entity into another; lookups follow the pointer.
    merged_into_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("entities.id"))
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())


class Item(Base):
    """One save: "I saved URL U from source S"."""

    __tablename__ = "items"
    __table_args__ = (
        UniqueConstraint("source", "canonical_url"),
        CheckConstraint(_one_of("source", Source), name="source"),
        CheckConstraint(_one_of("status", ItemStatus), name="status"),
        CheckConstraint("est_minutes IS NULL OR est_minutes >= 0", name="est_minutes_nonnegative"),
        # Only a manual note may lack a link (Phase 5, D44); both URL columns are empty together.
        CheckConstraint(
            "(url IS NULL) = (canonical_url IS NULL) AND (url IS NOT NULL OR source = 'manual')",
            name="url_or_note",
        ),
        Index("ix_items_tags", "tags", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)  # None only for a manual note (D44)
    canonical_url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    saved_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), index=True)
    raw_content: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'::text[]"))
    est_minutes: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        Text, server_default=text(repr(str(ItemStatus.SAVED))), index=True
    )
    why_saved: Mapped[str | None] = mapped_column(Text)  # the user's own note, never AI-written
    why_saved_guess: Mapped[str | None] = mapped_column(Text)  # Claude's guess (SPEC D25)
    content_meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )  # what the fetcher learned (author, duration_seconds, final_url, ...)
    enriched_at: Mapped[datetime | None] = mapped_column(TZ)
    entity_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("entities.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())


class Embedding(Base):
    """One vector per (entity, model). `vector` has no fixed dimension so models can coexist."""

    __tablename__ = "embeddings"
    __table_args__ = (
        UniqueConstraint("entity_id", "model"),
        CheckConstraint("dim > 0", name="dim_positive"),
        CheckConstraint("vector_dims(vector) = dim", name="dim_matches_vector"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    entity_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("entities.id", ondelete="CASCADE")
    )
    model: Mapped[str] = mapped_column(Text)
    dim: Mapped[int] = mapped_column(Integer)
    vector: Mapped[Any] = mapped_column(Vector())
    content_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class LlmCache(Base):
    """One row per distinct LLM request (SPEC §12): unchanged content + prompt isn't re-billed."""

    __tablename__ = "llm_cache"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    model: Mapped[str] = mapped_column(Text)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class Cluster(Base):
    """One topic pile (SPEC §12, Phase 3). The id survives rebuilds while the pile mostly does."""

    __tablename__ = "clusters"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    label: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(Text)
    # Frozen at each full rebuild, for joining new entities in between.
    embedding_model: Mapped[str | None] = mapped_column(Text)
    centroid: Mapped[Any | None] = mapped_column(Vector())
    join_similarity: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())


class ClusterMember(Base):
    """`score` is the cosine similarity to the cluster's centroid. One cluster per entity."""

    __tablename__ = "cluster_members"
    __table_args__ = (UniqueConstraint("entity_id"),)

    cluster_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("clusters.id", ondelete="CASCADE"), primary_key=True
    )
    entity_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("entities.id", ondelete="CASCADE"), primary_key=True
    )
    score: Mapped[float | None] = mapped_column(Float)
    added_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class Brief(Base):
    """Phase 4: one version of a topic's brief. A rewrite adds a row (the version history).

    Survives re-clustering (cluster_id is set to NULL when its cluster goes away).
    """

    __tablename__ = "briefs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    cluster_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("clusters.id", ondelete="SET NULL"), index=True
    )
    cluster_label: Mapped[str | None] = mapped_column(Text)  # the topic's name back then
    model: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)  # markdown, for `backlog brief`
    # The answer with item ids (see briefs.py), for the web page
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # The members it was written from
    entity_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), server_default=text("'{}'::bigint[]")
    )
    request_key: Mapped[str | None] = mapped_column(Text)  # llm_cache key of the request
    prompt_version: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class Event(Base):
    """Append-only log (a DB trigger rejects UPDATE/DELETE). No FKs, so history survives merges."""

    __tablename__ = "events"
    __table_args__ = (Index("ix_events_type_occurred_at", "type", "occurred_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    type: Mapped[str] = mapped_column(Text)
    item_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    entity_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    actor: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class Job(Base):
    """Postgres-backed queue row. Claimed with SELECT ... FOR UPDATE SKIP LOCKED (see jobs.py)."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(_one_of("status", JobStatus), name="status"),
        Index(
            "ix_jobs_claimable",
            "priority",
            "run_after",
            "id",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "uq_jobs_dedupe_key_active",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(Text, server_default=text(repr(str(JobStatus.QUEUED))))
    priority: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, server_default=text("5"))
    run_after: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(TZ)
    locked_by: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TZ)

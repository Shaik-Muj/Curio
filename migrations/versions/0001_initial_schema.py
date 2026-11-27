"""initial schema: items, entities, embeddings, clusters, briefs, events, jobs

Revision ID: 0001
Revises:
Create Date: 2026-11-21

Values are frozen here on purpose (no imports from backlog_brain): a migration must keep
producing the same schema even after the application code changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SOURCES = ("claude", "x", "youtube", "chrome", "manual")
ITEM_STATUSES = ("saved", "triaged", "consumed", "archived")
JOB_STATUSES = ("queued", "running", "done", "failed")


def _one_of(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _id() -> sa.Column:
    return sa.Column("id", sa.BigInteger, sa.Identity(always=True), nullable=False)


def _ts(name: str, *, nullable: bool = False, default_now: bool = True) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.text("now()") if default_now else None,
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "entities",
        _id(),
        sa.Column("canonical_url", sa.Text, nullable=True),
        sa.Column("title", sa.Text, nullable=True),
        sa.Column("merged_into_id", sa.BigInteger, nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_entities"),
        sa.UniqueConstraint("canonical_url", name="uq_entities_canonical_url"),
        sa.ForeignKeyConstraint(
            ["merged_into_id"], ["entities.id"], name="fk_entities_merged_into_id_entities"
        ),
        sa.CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id",
            name="ck_entities_not_merged_into_self",
        ),
    )

    op.create_table(
        "items",
        _id(),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("canonical_url", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=True),
        _ts("saved_at"),
        sa.Column("raw_content", sa.Text, nullable=True),
        sa.Column("summary", sa.Text, nullable=True),
        sa.Column(
            "tags",
            postgresql.ARRAY(sa.Text),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("est_minutes", sa.Integer, nullable=True),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'saved'")),
        sa.Column("why_saved", sa.Text, nullable=True),
        sa.Column("entity_id", sa.BigInteger, nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_items"),
        sa.UniqueConstraint("source", "canonical_url", name="uq_items_source_canonical_url"),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], name="fk_items_entity_id_entities"),
        sa.CheckConstraint(_one_of("source", SOURCES), name="ck_items_source"),
        sa.CheckConstraint(_one_of("status", ITEM_STATUSES), name="ck_items_status"),
        sa.CheckConstraint(
            "est_minutes IS NULL OR est_minutes >= 0", name="ck_items_est_minutes_nonnegative"
        ),
    )
    op.create_index("ix_items_entity_id", "items", ["entity_id"])
    op.create_index("ix_items_status", "items", ["status"])
    op.create_index("ix_items_saved_at", "items", ["saved_at"])
    op.create_index("ix_items_tags", "items", ["tags"], postgresql_using="gin")

    op.create_table(
        "embeddings",
        _id(),
        sa.Column("entity_id", sa.BigInteger, nullable=False),
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("dim", sa.Integer, nullable=False),
        sa.Column("vector", Vector(), nullable=False),
        sa.Column("content_hash", sa.Text, nullable=True),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_embeddings"),
        sa.UniqueConstraint("entity_id", "model", name="uq_embeddings_entity_id_model"),
        sa.ForeignKeyConstraint(
            ["entity_id"],
            ["entities.id"],
            name="fk_embeddings_entity_id_entities",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("dim > 0", name="ck_embeddings_dim_positive"),
        sa.CheckConstraint("vector_dims(vector) = dim", name="ck_embeddings_dim_matches_vector"),
    )

    op.create_table(
        "clusters",
        _id(),
        sa.Column("label", sa.Text, nullable=True),
        sa.Column("method", sa.Text, nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_clusters"),
    )

    op.create_table(
        "cluster_members",
        sa.Column("cluster_id", sa.BigInteger, nullable=False),
        sa.Column("entity_id", sa.BigInteger, nullable=False),
        sa.Column("score", sa.Float, nullable=True),
        _ts("added_at"),
        sa.PrimaryKeyConstraint("cluster_id", "entity_id", name="pk_cluster_members"),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["clusters.id"],
            name="fk_cluster_members_cluster_id_clusters",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"],
            ["entities.id"],
            name="fk_cluster_members_entity_id_entities",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_cluster_members_entity_id", "cluster_members", ["entity_id"])

    op.create_table(
        "briefs",
        _id(),
        sa.Column("cluster_id", sa.BigInteger, nullable=True),
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_briefs"),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["clusters.id"],
            name="fk_briefs_cluster_id_clusters",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_briefs_cluster_id", "briefs", ["cluster_id"])

    op.create_table(
        "events",
        _id(),
        _ts("occurred_at"),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("item_id", sa.BigInteger, nullable=True),  # no FK on purpose
        sa.Column("entity_id", sa.BigInteger, nullable=True),  # no FK on purpose
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_events"),
    )
    op.create_index("ix_events_item_id", "events", ["item_id"])
    op.create_index("ix_events_entity_id", "events", ["entity_id"])
    op.create_index("ix_events_type_occurred_at", "events", ["type", "occurred_at"])
    op.execute(
        """
        CREATE FUNCTION events_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'events is append-only: % is not allowed', TG_OP;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER events_append_only
        BEFORE UPDATE OR DELETE ON events
        FOR EACH ROW EXECUTE FUNCTION events_append_only()
        """
    )

    op.create_table(
        "jobs",
        _id(),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("status", sa.Text, nullable=False, server_default=sa.text("'queued'")),
        sa.Column("priority", sa.SmallInteger, nullable=False, server_default=sa.text("0")),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default=sa.text("5")),
        _ts("run_after"),
        _ts("locked_at", nullable=True, default_now=False),
        sa.Column("locked_by", sa.Text, nullable=True),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("dedupe_key", sa.Text, nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        _ts("finished_at", nullable=True, default_now=False),
        sa.PrimaryKeyConstraint("id", name="pk_jobs"),
        sa.CheckConstraint(_one_of("status", JOB_STATUSES), name="ck_jobs_status"),
    )
    op.create_index(
        "ix_jobs_claimable",
        "jobs",
        ["priority", "run_after", "id"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "uq_jobs_dedupe_key_active",
        "jobs",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.drop_table("jobs")
    op.execute("DROP TRIGGER IF EXISTS events_append_only ON events")
    op.drop_table("events")
    op.execute("DROP FUNCTION IF EXISTS events_append_only()")
    op.drop_table("briefs")
    op.drop_table("cluster_members")
    op.drop_table("clusters")
    op.drop_table("embeddings")
    op.drop_table("items")
    op.drop_table("entities")
    op.execute("DROP EXTENSION IF EXISTS vector")

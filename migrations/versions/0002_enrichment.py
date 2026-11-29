"""enrichment: why_saved_guess / content_meta / enriched_at, llm_cache, embedding ANN index

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: the per-model ANN index is tied to this model's dimension (SPEC §4, embeddings).
BGE_SMALL = "BAAI/bge-small-en-v1.5"
BGE_SMALL_DIM = 384


def upgrade() -> None:
    # Claude's guess lives apart from the user's own note in why_saved (SPEC D25).
    op.add_column("items", sa.Column("why_saved_guess", sa.Text, nullable=True))
    # What the fetcher learned: fetcher, final_url, author, duration_seconds, truncated, ...
    op.add_column(
        "items",
        sa.Column(
            "content_meta",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column("items", sa.Column("enriched_at", sa.DateTime(timezone=True), nullable=True))

    # One row per distinct LLM request, so re-runs with unchanged content + prompt cost nothing.
    op.create_table(
        "llm_cache",
        sa.Column("key", sa.Text, nullable=False),  # sha256 of model + params + rendered prompt
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("response", postgresql.JSONB, nullable=False),
        sa.Column("input_tokens", sa.Integer, nullable=True),
        sa.Column("output_tokens", sa.Integer, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("key", name="pk_llm_cache"),
    )

    op.execute(
        f"""
        CREATE INDEX ix_embeddings_bge_small_hnsw ON embeddings
        USING hnsw ((vector::vector({BGE_SMALL_DIM})) vector_cosine_ops)
        WHERE model = '{BGE_SMALL}'
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_embeddings_bge_small_hnsw")
    op.drop_table("llm_cache")
    op.drop_column("items", "enriched_at")
    op.drop_column("items", "content_meta")
    op.drop_column("items", "why_saved_guess")

"""topic briefs: structured body, the members a brief was written from, request key, tokens

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12

Every rewrite adds a row, so a topic's briefs are its version history (SPEC §12, Phase 4).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The topic's name when the brief was written: the brief outlives its cluster (SET NULL).
    op.add_column("briefs", sa.Column("cluster_label", sa.Text, nullable=True))
    # The members it was written from: "rewrite once N new items joined" compares against this.
    op.add_column(
        "briefs",
        sa.Column(
            "entity_ids",
            postgresql.ARRAY(sa.BigInteger),
            nullable=False,
            server_default=sa.text("'{}'::bigint[]"),
        ),
    )
    # The answer with item ids in place of prompt numbers; `content` keeps the markdown.
    op.add_column(
        "briefs",
        sa.Column("body", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    # The llm_cache key of the request: the same key again means nothing changed.
    op.add_column("briefs", sa.Column("request_key", sa.Text, nullable=True))
    op.add_column("briefs", sa.Column("prompt_version", sa.Text, nullable=True))
    op.add_column("briefs", sa.Column("input_tokens", sa.Integer, nullable=True))
    op.add_column("briefs", sa.Column("output_tokens", sa.Integer, nullable=True))


def downgrade() -> None:
    for column in (
        "output_tokens",
        "input_tokens",
        "prompt_version",
        "request_key",
        "body",
        "entity_ids",
        "cluster_label",
    ):
        op.drop_column("briefs", column)

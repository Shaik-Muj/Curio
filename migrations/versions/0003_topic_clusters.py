"""topic clusters: description, frozen centroid, join threshold; one cluster per entity

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("clusters", sa.Column("description", sa.Text, nullable=True))
    # Set by a full rebuild and frozen until the next one, so incremental joins can't drift.
    op.add_column("clusters", sa.Column("embedding_model", sa.Text, nullable=True))
    op.add_column("clusters", sa.Column("centroid", Vector(), nullable=True))
    op.add_column("clusters", sa.Column("join_similarity", sa.Float, nullable=True))
    # An entity is in at most one cluster.
    op.drop_index("ix_cluster_members_entity_id", table_name="cluster_members")
    op.create_unique_constraint("uq_cluster_members_entity_id", "cluster_members", ["entity_id"])


def downgrade() -> None:
    op.drop_constraint("uq_cluster_members_entity_id", "cluster_members", type_="unique")
    op.create_index("ix_cluster_members_entity_id", "cluster_members", ["entity_id"])
    op.drop_column("clusters", "join_similarity")
    op.drop_column("clusters", "centroid")
    op.drop_column("clusters", "embedding_model")
    op.drop_column("clusters", "description")

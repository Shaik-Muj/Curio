"""notes without a link: items.url and canonical_url may be NULL for manual notes

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-13

Phase 5 (SPEC D44): `add_to_backlog` from a chat can save a note with no URL, such as "save this
chat". Only manual items may lack a link, and the two URL columns are empty together. Postgres
treats NULLs as distinct, so UNIQUE (source, canonical_url) still holds for every saved link.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("items", "url", nullable=True)
    op.alter_column("items", "canonical_url", nullable=True)
    op.create_check_constraint(
        op.f("ck_items_url_or_note"),
        "items",
        "(url IS NULL) = (canonical_url IS NULL) AND (url IS NOT NULL OR source = 'manual')",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM items WHERE url IS NULL) THEN
                RAISE EXCEPTION 'cannot downgrade: some saved notes have no link';
            END IF;
        END $$
        """
    )
    op.drop_constraint(op.f("ck_items_url_or_note"), "items", type_="check")
    op.alter_column("items", "canonical_url", nullable=False)
    op.alter_column("items", "url", nullable=False)

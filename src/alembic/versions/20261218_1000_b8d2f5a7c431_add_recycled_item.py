"""The recycle bin: a deleted title is kept whole until the bin is emptied.

One row per deleted title, holding every row it owned as JSON, so that nothing
that lists, scrapes or re-caches the library can see it (see
``program/recycle``).

Revision ID: b8d2f5a7c431
Revises: a7c4e9b21d38
"""

import sqlalchemy as sa
from alembic import op

revision = "b8d2f5a7c431"
down_revision = "a7c4e9b21d38"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "RecycledItem",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("original_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("poster_path", sa.String(), nullable=True),
        sa.Column("tpdb_id", sa.String(), nullable=True),
        sa.Column("tmdb_id", sa.String(), nullable=True),
        sa.Column("tvdb_id", sa.String(), nullable=True),
        sa.Column("imdb_id", sa.String(), nullable=True),
        sa.Column("release", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claims", sa.JSON(), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_RecycledItem_original_id", "RecycledItem", ["original_id"])
    op.create_index("ix_RecycledItem_tpdb_id", "RecycledItem", ["tpdb_id"])
    op.create_index("ix_RecycledItem_deleted_at", "RecycledItem", ["deleted_at"])


def downgrade() -> None:
    op.drop_table("RecycledItem")

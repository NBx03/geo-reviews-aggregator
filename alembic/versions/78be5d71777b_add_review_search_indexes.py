"""add_review_search_indexes

Revision ID: 78be5d71777b
Revises: c94e6513edf6
Create Date: 2026-12-02 11:40:16.434027

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "78be5d71777b"
down_revision: str | Sequence[str] | None = "c94e6513edf6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Enable pg_trgm extension and add GIN + composite B-tree indexes on reviews."""
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_index(
        "ix_reviews_text_trgm",
        "reviews",
        ["text"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"text": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_reviews_source_deleted_rating_pub",
        "reviews",
        ["location_source_id", "is_deleted_at_source", "rating", sa.text("published_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_reviews_deleted_pub",
        "reviews",
        ["is_deleted_at_source", sa.text("published_at DESC")],
        unique=False,
    )


def downgrade() -> None:
    """Drop review search indexes."""
    op.drop_index("ix_reviews_deleted_pub", table_name="reviews")
    op.drop_index("ix_reviews_source_deleted_rating_pub", table_name="reviews")
    op.drop_index("ix_reviews_text_trgm", table_name="reviews")

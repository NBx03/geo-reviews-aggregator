"""add_location_source_backfill_cursor

Revision ID: c94e6513edf6
Revises: 2e26b00254c5
Create Date: 2026-12-01 13:49:49.985976

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c94e6513edf6"
down_revision: str | Sequence[str] | None = "2e26b00254c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply migration changes."""
    op.add_column(
        "location_sources",
        sa.Column("backfill_cursor", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    """Revert migration changes."""
    op.drop_column("location_sources", "backfill_cursor")

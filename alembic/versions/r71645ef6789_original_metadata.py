"""Retain passive, pre-import XML separately from editable issue metadata."""

import sqlalchemy as sa

from alembic import op

revision = "r71645ef6789"
down_revision = "q60534de5678"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing XML might already be Pullbox's own output. Never backfill it.
    op.add_column("library_files", sa.Column("original_metadata", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("library_files", "original_metadata")

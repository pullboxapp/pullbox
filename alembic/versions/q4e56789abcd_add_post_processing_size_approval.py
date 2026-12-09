"""Persist a one-attempt archive size approval with its download."""

import sqlalchemy as sa

from alembic import op

revision = "q4e56789abcd"
down_revision = "p3d456789abc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("download_history", sa.Column("post_processing_size_approval", sa.JSON()))


def downgrade() -> None:
    op.drop_column("download_history", "post_processing_size_approval")

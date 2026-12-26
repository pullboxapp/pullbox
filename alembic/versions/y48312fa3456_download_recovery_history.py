"""Retain client recovery decisions for the lifetime of the download."""

import sqlalchemy as sa

from alembic import op

revision = "y48312fa3456"
down_revision = "x37201ef2345"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("download_history", sa.Column("recovery_history", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("download_history", "recovery_history")

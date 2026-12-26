"""Keep per-attempt reconciliation evidence independent of Intervention reviews."""

import sqlalchemy as sa

from alembic import op

revision = "x37201ef2345"
down_revision = "w26190de1234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("download_history", sa.Column("submission_hold", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("download_history", "submission_hold")

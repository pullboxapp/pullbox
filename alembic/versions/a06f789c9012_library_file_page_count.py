"""Track the reader's file page count separately from the issue catalog."""

import sqlalchemy as sa

from alembic import op

revision = "a06f789c9012"
down_revision = "z95e678b8901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Archive inspection belongs to registration/rescan, never a schema migration.
    op.add_column("library_files", sa.Column("page_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM library_files WHERE page_count IS NOT NULL LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Downgrade would lose file page counts. Restore the pre-upgrade backup.")
    op.drop_column("library_files", "page_count")

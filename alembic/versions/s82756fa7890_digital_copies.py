"""Associate referenced additional copies without changing primary placements."""

import sqlalchemy as sa

from alembic import op

revision = "s82756fa7890"
down_revision = "r71645ef6789"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Inline constraints avoid rebuilding library_files and its dependent tables on SQLite.
    op.execute(
        "ALTER TABLE library_files ADD COLUMN copy_issue_id INTEGER "
        "REFERENCES issues(id) ON DELETE CASCADE CONSTRAINT ck_library_file_copy "
        "CHECK (copy_issue_id IS NULL OR (issue_id IS NULL AND storage_mode = 'referenced'))"
    )
    op.create_index("ix_library_files_copy_issue", "library_files", ["copy_issue_id"])


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM library_files WHERE copy_issue_id IS NOT NULL LIMIT 1")
    ):
        raise RuntimeError("Unlink additional digital copies before downgrading.")
    op.drop_index("ix_library_files_copy_issue", table_name="library_files")
    op.drop_column("library_files", "copy_issue_id")

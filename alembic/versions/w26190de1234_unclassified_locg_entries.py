"""Distinguish untyped LOCG entries from confirmed supplementary material."""

from alembic import op

revision = "w26190de1234"
down_revision = "v15089cd0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE issue_contents SET content_kind = 'unclassified'
        WHERE source = 'locg' AND lower(trim(content_type)) IN ('unknown', 'unclassified', '')
        AND (content_kind = 'supplement' OR content_kind IS NULL)
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE issue_contents SET content_kind = 'supplement'
        WHERE source = 'locg' AND lower(trim(content_type)) IN ('unknown', 'unclassified', '')
        AND content_kind = 'unclassified'
    """)

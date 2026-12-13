"""Store verified issue contents without inferring records from titles or files."""

import sqlalchemy as sa

from alembic import op

revision = "w62b345e5678"
down_revision = "v51a234d4567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_contents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "issue_id", sa.Integer, sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("issue_external_id", sa.String(255), nullable=False),
        sa.Column("series_external_id", sa.String(255), nullable=False),
        sa.Column("sequence_number", sa.Integer, nullable=False),
        sa.Column("content_type", sa.String(255), nullable=False),
        sa.Column("title", sa.String(255), nullable=True),
        sa.Column(
            "title_inferred",
            sa.Boolean(create_constraint=True, name="ck_content_inferred"),
            nullable=False,
        ),
        sa.Column("feature", sa.String(255), nullable=True),
        sa.Column("synopsis", sa.Text, nullable=True),
        sa.Column("first_line", sa.String(255), nullable=True),
        sa.Column("job_number", sa.String(25), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("page_count_thousandths", sa.BigInteger, nullable=True),
        sa.Column(
            "page_count_uncertain",
            sa.Boolean(create_constraint=True, name="ck_content_uncertain"),
            nullable=False,
        ),
        sa.UniqueConstraint("issue_id", "source", "external_id", name="uq_issue_content_entry"),
        sa.CheckConstraint("length(content_type) BETWEEN 1 AND 255", name="ck_content_type"),
        sa.CheckConstraint(
            "page_count_thousandths IS NULL OR page_count_thousandths BETWEEN 0 AND 9999999999",
            name="ck_content_pages",
        ),
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_contents LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue contents. Restore the backup.")
    op.drop_table("issue_contents")

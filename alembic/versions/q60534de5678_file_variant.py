"""Keep digital cover decisions separate from catalog entries and issue status."""

import sqlalchemy as sa

from alembic import op

revision = "q60534de5678"
down_revision = "p5f423cd4567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_file_variants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "library_file_id",
            sa.Integer(),
            sa.ForeignKey("library_files.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "variant_id", sa.Integer(), sa.ForeignKey("issue_variants.id", ondelete="SET NULL")
        ),
        sa.Column("placement", sa.String(64), nullable=False),
        sa.Column("evidence", sa.String(64)),
        sa.Column("revision", sa.String(32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("library_file_id", name="uq_file_variant_file"),
        sa.CheckConstraint(
            "variant_id IS NULL OR evidence IS NOT NULL", name="ck_file_variant_evidence"
        ),
    )
    op.create_index("ix_file_variant_variant", "library_file_variants", ["variant_id"])


def downgrade() -> None:
    op.drop_table("library_file_variants")

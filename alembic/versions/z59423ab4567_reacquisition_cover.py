"""Retain a verified manual cover choice until the issue's next acquisition."""

import sqlalchemy as sa

from alembic import op

revision = "z59423ab4567"
down_revision = "y48312fa3456"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_cover_recoveries",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "variant_id",
            sa.Integer(),
            sa.ForeignKey("issue_variants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("evidence", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("issue_id", name="uq_cover_recovery_issue"),
        sa.CheckConstraint(
            "length(file_hash) = 64 AND length(evidence) = 64", name="ck_cover_recovery_proof"
        ),
    )
    op.create_index("ix_cover_recovery_variant", "issue_cover_recoveries", ["variant_id"])


def downgrade() -> None:
    op.drop_table("issue_cover_recoveries")

"""Bounded, value-free metadata decisions, separate from current baselines."""

import sqlalchemy as sa

from alembic import op

revision = "a60534bc5678"
down_revision = "z59423ab4567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "metadata_change_journal"
    op.create_table(
        table,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("series_id", sa.Integer(), sa.ForeignKey("series.id", ondelete="CASCADE")),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE")),
        sa.Column("story_arc_id", sa.Integer(), sa.ForeignKey("story_arcs.id", ondelete="CASCADE")),
        sa.Column("revision", sa.Integer()),
        sa.Column("workflow", sa.String(48), nullable=False),
        sa.Column("correlation_id", sa.String(160), nullable=False),
        sa.Column("operation_id", sa.String(160), nullable=False),
        sa.Column("parent_operation_id", sa.String(160)),
        sa.Column("decisions", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "CASE WHEN series_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN issue_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN story_arc_id IS NULL THEN 0 ELSE 1 END = 1",
            name="ck_metadata_change_target",
        ),
    )
    for col in ("series_id", "issue_id", "story_arc_id", "created_at", "correlation_id"):
        op.create_index(f"ix_metadata_change_journal_{col}", table, [col])


def downgrade() -> None:
    op.drop_table("metadata_change_journal")

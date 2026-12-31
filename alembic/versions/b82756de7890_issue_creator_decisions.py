"""Keep issue-specific creator choices separate from shared profiles."""

import sqlalchemy as sa

from alembic import op

revision = "b82756de7890"
down_revision = "b71645cd6789"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_creator_decisions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("issue_id", sa.Integer, nullable=False),
        sa.Column("creator_id", sa.Integer, nullable=False),
        sa.Column(
            "profile_id", sa.Integer, sa.ForeignKey("creator_profiles.id", ondelete="SET NULL")
        ),
        sa.Column("decision", sa.String(12), nullable=False),
        sa.Column("credit_key", sa.String(64), nullable=False),
        sa.Column("evidence_key", sa.String(64)),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["issue_id", "creator_id"],
            ["issue_creators.issue_id", "issue_creators.creator_id"],
            ondelete="CASCADE",
            name="fk_issue_creator_decision_credit",
        ),
        sa.UniqueConstraint("issue_id", "creator_id", name="uq_issue_creator_decision"),
        sa.CheckConstraint(
            "decision IN ('confirmed','local','undone')", name="ck_issue_creator_decision"
        ),
    )
    op.create_index(
        "ix_issue_creator_decisions_profile_id", "issue_creator_decisions", ["profile_id"]
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM issue_creator_decisions LIMIT 1")):
        raise RuntimeError("Downgrade would discard issue creator decisions. Restore the backup.")
    op.drop_table("issue_creator_decisions")

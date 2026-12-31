"""Bind local character choices to a single saved cast member."""

import sqlalchemy as sa

from alembic import op

revision = "b93867ef8901"
down_revision = "b82756de7890"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_character_decisions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "appearance_id",
            sa.Integer,
            sa.ForeignKey("issue_appearances.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "profile_id", sa.Integer, sa.ForeignKey("library_characters.id", ondelete="SET NULL")
        ),
        sa.Column("decision", sa.String(12), nullable=False),
        sa.Column("evidence_key", sa.String(64)),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("appearance_id", name="uq_issue_character_decision"),
        sa.CheckConstraint(
            "decision IN ('confirmed','local','undone')", name="ck_issue_character_decision"
        ),
    )
    op.create_index(
        "ix_issue_character_decisions_profile_id", "issue_character_decisions", ["profile_id"]
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM issue_character_decisions LIMIT 1")):
        raise RuntimeError("Downgrade would discard issue character decisions. Restore the backup.")
    op.drop_table("issue_character_decisions")

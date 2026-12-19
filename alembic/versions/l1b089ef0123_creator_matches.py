"""Persist reversible creator decisions and exact cover-edition evidence."""

import sqlalchemy as sa

from alembic import op

revision = "l1b089ef0123"
down_revision = "k0a978de9012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("creator_credits", sa.Column("cover_upc", sa.String(17)))
    op.create_table(
        "creator_matches",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "anchor_id",
            sa.Integer,
            sa.ForeignKey("creator_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_id",
            sa.Integer,
            sa.ForeignKey("creator_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope_key", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(12), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("anchor_id", "target_id", name="uq_creator_match_pair"),
        sa.CheckConstraint("anchor_id <> target_id", name="ck_creator_match_distinct"),
        sa.CheckConstraint(
            "decision IN ('confirmed','rejected','undone')", name="ck_creator_match_decision"
        ),
    )
    op.create_index("ix_creator_matches_target_id", "creator_matches", ["target_id"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM creator_matches LIMIT 1")):
        raise RuntimeError("Downgrade would discard creator reviews. Restore the backup.")
    op.drop_table("creator_matches")
    op.drop_column("creator_credits", "cover_upc")

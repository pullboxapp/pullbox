"""Store reversible, operator-reviewed LOCG character associations."""

import sqlalchemy as sa

from alembic import op

revision = "h7d645ab6789"
down_revision = "g6c534fa5678"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "character_matches",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "locg_id",
            sa.Integer,
            sa.ForeignKey("library_characters.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "target_id",
            sa.Integer,
            sa.ForeignKey("library_characters.id", ondelete="CASCADE"),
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
        sa.CheckConstraint("locg_id <> target_id", name="ck_character_match_distinct"),
        sa.CheckConstraint(
            "decision IN ('confirmed','rejected','undone')", name="ck_character_match_decision"
        ),
        sa.UniqueConstraint("locg_id", "target_id", name="uq_character_match_pair"),
    )
    for column in ("locg_id", "target_id"):
        confirmed = sa.text("decision = 'confirmed'")
        op.create_index(
            f"uq_character_match_{column}",
            "character_matches",
            [column],
            unique=True,
            sqlite_where=confirmed,
            postgresql_where=confirmed,
        )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM character_matches WHERE decision <> 'undone' LIMIT 1")
    ):
        raise RuntimeError("Downgrade would discard character reviews. Restore the backup.")
    op.drop_table("character_matches")

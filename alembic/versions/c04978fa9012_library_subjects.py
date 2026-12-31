"""Add typed identities for teams, locations and universes without rewriting owner tables."""

import sqlalchemy as sa

from alembic import op

revision = "c04978fa9012"
down_revision = "b93867ef8901"
branch_labels = None
depends_on = None


def _columns():
    return (
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def upgrade() -> None:
    op.create_table(
        "library_subjects",
        *_columns(),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(4096), nullable=False),
        sa.Column("source", sa.String(32)),
        sa.Column("external_id", sa.String(255)),
        sa.Column("universe_id", sa.String(255), nullable=False, server_default=""),
        sa.Column("designation", sa.String(4096)),
        sa.Column("disambiguation", sa.String(255)),
        sa.CheckConstraint("kind IN ('teams','locations','universes')", name="ck_subject_kind"),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_subject_name"),
        sa.CheckConstraint(
            "(source IS NULL AND external_id IS NULL) OR "
            "(source IS NOT NULL AND external_id IS NOT NULL AND length(external_id) > 0)",
            name="ck_subject_provider",
        ),
        sa.UniqueConstraint(
            "kind", "source", "external_id", "universe_id", name="uq_subject_identity"
        ),
    )
    op.create_table(
        "subject_memberships",
        *_columns(),
        sa.Column(
            "subject_id",
            sa.Integer,
            sa.ForeignKey("library_subjects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "appearance_id", sa.Integer, sa.ForeignKey("issue_appearances.id", ondelete="CASCADE")
        ),
        sa.Column(
            "universe_id", sa.Integer, sa.ForeignKey("issue_universes.id", ondelete="CASCADE")
        ),
        sa.Column(
            "content_appearance_id",
            sa.Integer,
            sa.ForeignKey("content_appearances.id", ondelete="CASCADE"),
        ),
        sa.Column(
            "character_team_id", sa.Integer, sa.ForeignKey("character_teams.id", ondelete="CASCADE")
        ),
        sa.CheckConstraint(
            "CASE WHEN appearance_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN universe_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN content_appearance_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN character_team_id IS NULL THEN 0 ELSE 1 END = 1",
            name="ck_subject_owner",
        ),
        sa.UniqueConstraint("appearance_id", name="uq_subject_appearance"),
        sa.UniqueConstraint("universe_id", name="uq_subject_universe"),
        sa.UniqueConstraint("content_appearance_id", name="uq_subject_content"),
        sa.UniqueConstraint("character_team_id", name="uq_subject_character_team"),
    )
    op.create_index("ix_subject_memberships_subject_id", "subject_memberships", ["subject_id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM library_subjects LIMIT 1")):
        raise RuntimeError("Downgrade would discard subject identities. Restore the backup.")
    op.drop_table("subject_memberships")
    op.drop_table("library_subjects")

"""Keep exact appearances distinct from free-text cast evidence."""

import sqlalchemy as sa

from alembic import op

revision = "y84d567a7890"
down_revision = "x73c456f6789"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.add_column("issue_contents", sa.Column("cast_text", sa.Text, nullable=True))
    op.create_table(
        "content_appearances",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "content_id",
            sa.Integer,
            sa.ForeignKey("issue_contents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("resource_external_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("name_external_id", sa.String(255), nullable=True),
        sa.Column("disambiguation", sa.String(255), nullable=True),
        sa.Column("designation", sa.String(255), nullable=True),
        sa.Column("universe_external_id", sa.String(255), nullable=True),
        sa.Column("role_external_id", sa.String(255), nullable=True),
        sa.Column("role", sa.String(255), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column(
            "is_flashback",
            sa.Boolean(create_constraint=True, name="ck_ca_is_flashback"),
            nullable=True,
        ),
        sa.Column(
            "is_origin", sa.Boolean(create_constraint=True, name="ck_ca_is_origin"), nullable=True
        ),
        sa.Column(
            "is_death", sa.Boolean(create_constraint=True, name="ck_ca_is_death"), nullable=True
        ),
        sa.UniqueConstraint(
            "content_id", "kind", "position", name="uq_content_appearance_position"
        ),
        sa.UniqueConstraint(
            "content_id", "kind", "external_id", name="uq_content_appearance_external"
        ),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_appearance_position"),
        sa.CheckConstraint(
            "kind IN ('characters','teams','locations','universes')",
            name="ck_content_appearance_kind",
        ),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 255", name="ck_content_appearance_name"),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM content_appearances UNION ALL "
            "SELECT 1 FROM issue_contents WHERE cast_text IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose content appearances. Restore the backup.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.drop_table("content_appearances")
    op.drop_column("issue_contents", "cast_text")

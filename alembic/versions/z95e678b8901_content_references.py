"""Keep explicit story references separate from tracked arcs and issue-level titles."""

import sqlalchemy as sa

from alembic import op

revision = "z95e678b8901"
down_revision = "y84d567a7890"
branch_labels = None
depends_on = None


def _base_columns() -> list[sa.Column]:
    return [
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
    ]


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.add_column("issue_contents", sa.Column("reprint_notes", sa.Text, nullable=True))
    op.create_table(
        "content_arc_references",
        *_base_columns(),
        sa.Column("arc_external_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("disambiguation", sa.String(255), nullable=True),
        sa.UniqueConstraint("content_id", "arc_external_id", name="uq_content_arc_reference"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 255", name="ck_content_arc_name"),
    )
    op.create_table(
        "content_reprints",
        *_base_columns(),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("direction", sa.String(16), nullable=False),
        sa.Column("related_issue_external_id", sa.String(255), nullable=False),
        sa.Column("related_story_external_id", sa.String(255), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.UniqueConstraint("content_id", "external_id", name="uq_content_reprint_external"),
        sa.CheckConstraint(
            "direction IN ('origin','destination')", name="ck_content_reprint_direction"
        ),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM content_arc_references UNION ALL SELECT 1 FROM content_reprints "
            "UNION ALL SELECT 1 FROM issue_contents WHERE reprint_notes IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose content references. Restore the backup.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.drop_table("content_reprints")
    op.drop_table("content_arc_references")
    op.drop_column("issue_contents", "reprint_notes")

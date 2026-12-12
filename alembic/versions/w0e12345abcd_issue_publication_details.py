"""Store the printed issue publisher and ordered cover brands, not series imprints."""

import sqlalchemy as sa

from alembic import op

revision = "w0e12345abcd"
down_revision = "v9d01234fabc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("indicia_publisher", sa.String(255), nullable=True))
    op.create_table(
        "issue_cover_brands",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "issue_id", sa.Integer, sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.UniqueConstraint("issue_id", "position", name="uq_issue_cover_brand_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_cover_brand_position"),
    )


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.execute(sa.text("SELECT 1 FROM issue_cover_brands LIMIT 1")).first()
        or db.execute(
            sa.text("SELECT 1 FROM issues WHERE indicia_publisher IS NOT NULL LIMIT 1")
        ).first()
    ):
        raise RuntimeError(
            "Downgrade would lose indicia publishers or cover brands. "
            "Restore the pre-upgrade backup."
        )
    op.drop_table("issue_cover_brands")
    op.drop_column("issues", "indicia_publisher")

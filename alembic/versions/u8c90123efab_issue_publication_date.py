"""Keep the printed date separate from exact cover and store dates."""

import sqlalchemy as sa

from alembic import op

revision = "u8c90123efab"
down_revision = "t7b89012defa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("publication_date", sa.String(255), nullable=True))
    op.add_column("issues", sa.Column("publication_date_iso", sa.String(10), nullable=True))
    op.add_column("issues", sa.Column("publication_date_precision", sa.String(5), nullable=True))
    op.add_column("issues", sa.Column("publication_date_uncertain", sa.Boolean(), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.execute(
            sa.text(
                "SELECT 1 FROM issues WHERE publication_date IS NOT NULL "
                "OR publication_date_iso IS NOT NULL OR publication_date_precision IS NOT NULL "
                "OR publication_date_uncertain IS NOT NULL LIMIT 1"
            )
        ).first()
        or db.execute(
            sa.text("SELECT 1 FROM issue_metadata_baselines WHERE snapshot_json LIKE :key LIMIT 1"),
            {"key": '%"publication_date"%'},
        ).first()
    ):
        raise RuntimeError(
            "Downgrade would lose publication dates or locks. Restore the pre-upgrade backup."
        )
    op.drop_column("issues", "publication_date_uncertain")
    op.drop_column("issues", "publication_date_precision")
    op.drop_column("issues", "publication_date_iso")
    op.drop_column("issues", "publication_date")

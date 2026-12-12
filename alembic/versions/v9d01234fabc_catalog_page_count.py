"""Preserve fractional or uncertain catalog counts separately from integer PageCount."""

import sqlalchemy as sa

from alembic import op

revision = "v9d01234fabc"
down_revision = "u8c90123efab"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("page_count_milli", sa.Integer(), nullable=True))
    op.add_column("issues", sa.Column("page_count_uncertain", sa.Boolean(), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM issues WHERE page_count_milli IS NOT NULL "
            "OR page_count_uncertain IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Downgrade would lose catalog page counts. Restore the pre-upgrade backup."
        )
    op.drop_column("issues", "page_count_uncertain")
    op.drop_column("issues", "page_count_milli")

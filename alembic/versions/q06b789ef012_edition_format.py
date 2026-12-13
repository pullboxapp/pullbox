"""Store the accepted edition format independently of series and file classification."""

import json

import sqlalchemy as sa

from alembic import op

revision = "q06b789ef012"
down_revision = "p95a678def01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_editions SET id=id WHERE 1=0")
    op.add_column("issue_editions", sa.Column("edition_format", sa.String(255), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text("SELECT 1 FROM issue_editions WHERE edition_format IS NOT NULL LIMIT 1")):
        raise RuntimeError("Downgrade would lose an edition format. Restore the backup.")
    # A protected clear has an origin even when the column is null.
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
               WHERE snapshot_json LIKE '%"edition_format"%'"""
        )
    ):
        if any(o.get("field") == "edition_format" for o in json.loads(raw).get("origins", [])):
            raise RuntimeError("Downgrade would lose edition format protection.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_editions SET id=id WHERE 1=0")
    op.drop_column("issue_editions", "edition_format")

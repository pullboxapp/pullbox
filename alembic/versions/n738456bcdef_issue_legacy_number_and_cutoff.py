"""Store issue legacy numbering and final order cutoff without inferring either."""

import json

import sqlalchemy as sa

from alembic import op

revision = "n738456bcdef"
down_revision = "m627345abcde"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    op.add_column("issues", sa.Column("legacy_number", sa.String(255), nullable=True))
    op.add_column("issues", sa.Column("foc_date", sa.Date(), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(
        sa.text(
            "SELECT 1 FROM issues WHERE legacy_number IS NOT NULL OR foc_date IS NOT NULL LIMIT 1"
        )
    ):
        raise RuntimeError(
            "Downgrade would lose legacy numbers or cutoff dates. Restore the backup."
        )
    # Null columns can still represent a deliberately protected blank.
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
           WHERE snapshot_json LIKE '%"legacy_number"%' OR snapshot_json LIKE '%"foc_date"%'"""
        )
    ):
        if any(
            o.get("field") in ("legacy_number", "foc_date")
            for o in json.loads(raw).get("origins", [])
        ):
            raise RuntimeError("Downgrade would lose legacy number or cutoff metadata.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    op.drop_column("issues", "foc_date")
    op.drop_column("issues", "legacy_number")

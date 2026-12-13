"""Store edition descriptions without inferring a printing from a barcode or cover."""

import json

import sqlalchemy as sa

from alembic import op

revision = "o849567cdef0"
down_revision = "n738456bcdef"
branch_labels = None
depends_on = None

_FIELDS = ("variant_name", "cover_type", "printing")


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_editions SET id=id WHERE 1=0")
    for field in _FIELDS:
        op.add_column("issue_editions", sa.Column(field, sa.String(255), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(
        sa.text(
            """SELECT 1 FROM issue_editions WHERE variant_name IS NOT NULL
           OR cover_type IS NOT NULL OR printing IS NOT NULL LIMIT 1"""
        )
    ):
        raise RuntimeError("Downgrade would lose edition labels. Restore the backup.")
    # A protected blank still has an origin even when all three columns are null.
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
           WHERE snapshot_json LIKE '%"variant_name"%' OR snapshot_json LIKE '%"cover_type"%'
           OR snapshot_json LIKE '%"printing"%'"""
        )
    ):
        if any(o.get("field") in _FIELDS for o in json.loads(raw).get("origins", [])):
            raise RuntimeError("Downgrade would lose protection for edition labels.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_editions SET id=id WHERE 1=0")
    for field in reversed(_FIELDS):
        op.drop_column("issue_editions", field)

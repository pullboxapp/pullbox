"""Allow one distributor stock code alongside the accepted retail identifiers."""

import json

import sqlalchemy as sa

from alembic import op

revision = "p95a678def01"
down_revision = "o849567cdef0"
branch_labels = None
depends_on = None

_TABLE = "issue_edition_identifiers"
_SCHEME = "ck_edition_identifier_scheme"


def _change_scheme(*, allow_sku: bool) -> None:
    if op.get_bind().dialect.name == "sqlite":
        # Start a transaction before Alembic rebuilds the identifier table.
        op.execute("UPDATE issue_edition_identifiers SET id=id WHERE 1=0")
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_SCHEME, type_="check")
        batch.alter_column(
            "normalized",
            existing_type=sa.String(14 if allow_sku else 40),
            type_=sa.String(40 if allow_sku else 14),
            existing_nullable=False,
        )
        batch.create_check_constraint(
            _SCHEME,
            "scheme IN ('isbn','upc','gtin','sku')"
            if allow_sku
            else "scheme IN ('isbn','upc','gtin')",
        )


def upgrade() -> None:
    _change_scheme(allow_sku=True)


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(
        sa.text(
            "SELECT 1 FROM issue_edition_identifiers "
            "WHERE scheme='sku' OR length(normalized)>14 LIMIT 1"
        )
    ):
        raise RuntimeError(
            "Downgrade would lose distributor SKU or identifier data. Restore the backup."
        )
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
           WHERE snapshot_json LIKE '%"distributor_sku"%'"""
        )
    ):
        if any(o.get("field") == "distributor_sku" for o in json.loads(raw).get("origins", [])):
            raise RuntimeError("Downgrade would lose distributor SKU protection.")
    _change_scheme(allow_sku=False)

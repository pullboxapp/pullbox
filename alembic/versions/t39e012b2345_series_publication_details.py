"""Store accepted series publication facts independently of individual issues."""

import json

import sqlalchemy as sa

from alembic import op

revision = "t39e012b2345"
down_revision = "s28d901a1234"
branch_labels = None
depends_on = None

_LABELS = ("country", "publication_frequency", "color", "dimensions", "paper_stock", "binding")
_FLAGS = ("year_start_uncertain", "year_end_uncertain")
_FIELDS = (*_LABELS, *_FLAGS, "publication_notes")


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE series SET id=id WHERE 1=0")
    # A nullable inline FK avoids rebuilding SQLite's heavily referenced series table.
    op.execute(
        "ALTER TABLE series ADD COLUMN imprint_id INTEGER "
        "REFERENCES imprints(id) ON DELETE SET NULL"
    )
    op.create_index("ix_series_imprint_id", "series", ["imprint_id"])
    for name in _LABELS:
        op.add_column("series", sa.Column(name, sa.String(255), nullable=True))
    for name in _FLAGS:
        op.add_column("series", sa.Column(name, sa.Boolean(), nullable=True))
    op.add_column("series", sa.Column("publication_notes", sa.Text(), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    series = sa.table("series", *(sa.column(name) for name in (*_FIELDS, "imprint_id")))
    used = sa.or_(*(column.is_not(None) for column in series.c))
    if db.scalar(sa.select(sa.literal(1)).select_from(series).where(used).limit(1)):
        raise RuntimeError("Downgrade would lose series publication details. Restore the backup.")
    fields = {*_FIELDS, "imprint"}
    for raw in db.scalars(sa.text("SELECT snapshot_json FROM series_metadata_baselines")):
        if any(o.get("field") in fields for o in json.loads(raw).get("origins", [])):
            raise RuntimeError("Downgrade would lose series publication metadata.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE series SET id=id WHERE 1=0")
    op.drop_index("ix_series_imprint_id", table_name="series")
    for name in (*reversed(_FIELDS), "imprint_id"):
        op.drop_column("series", name)

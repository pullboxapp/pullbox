"""Store provider Story Arc publication facts independently of chapter order."""

import json

import sqlalchemy as sa

from alembic import op

revision = "u40f123c3456"
down_revision = "t39e012b2345"
branch_labels = None
depends_on = None

_COLUMNS = {
    "sort_title": sa.String(500),
    "language": sa.String(100),
    "year_first_published": sa.Integer(),
    "year_first_published_uncertain": sa.Boolean(),
    "disambiguation": sa.String(255),
    "arc_notes": sa.Text(),
}


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE story_arcs SET id=id WHERE 1=0")
    for name, datatype in _COLUMNS.items():
        op.add_column("story_arcs", sa.Column(name, datatype, nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        op.execute("UPDATE story_arcs SET id=id WHERE 1=0")
    arcs = sa.table("story_arcs", *(sa.column(key) for key in _COLUMNS))
    used = sa.or_(*(column.is_not(None) for column in arcs.c))
    if db.scalar(sa.select(sa.literal(1)).select_from(arcs).where(used).limit(1)):
        raise RuntimeError(
            "Downgrade would lose Story Arc publication details. Restore the backup."
        )
    for raw in db.scalars(sa.text("SELECT snapshot_json FROM story_arc_metadata_baselines")):
        snapshot = json.loads(raw)
        if any(o.get("field") in _COLUMNS for o in snapshot.get("origins", [])) or any(
            snapshot.get("values", {}).get(key) is not None for key in _COLUMNS
        ):
            raise RuntimeError("Downgrade would lose Story Arc publication metadata.")
    for name in reversed(_COLUMNS):
        op.drop_column("story_arcs", name)

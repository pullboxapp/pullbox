"""Project accepted series volume and language facts without changing provenance."""

import json

import sqlalchemy as sa

from alembic import op

revision = "c28190be1234"
down_revision = "b17089ad0123"
branch_labels = None
depends_on = None


def _facts(raw: str | None) -> tuple[str | None, int | None, str | None]:
    values = json.loads(raw)["values"] if raw is not None else {}
    volume, count, language = (values.get(k) for k in ("volume", "volume_count", "language"))
    if any(
        label is not None and (not isinstance(label, str) or len(label) > 100)
        for label in (volume, language)
    ) or (count is not None and (type(count) is not int or not 1 <= count <= 2**31 - 1)):
        raise RuntimeError("Invalid saved series publication facts. Check the backup.")
    return volume, count, language


def _batches(db):
    # Finish each query before changing the table; PostgreSQL holds streaming cursors open.
    after = None
    while batch := db.execute(
        sa.text(
            "SELECT s.id,s.volume,s.volume_count,s.language,b.snapshot_json FROM series s "
            "LEFT JOIN series_metadata_baselines b ON b.series_id=s.id "
            "WHERE s.id > :after OR :after IS NULL ORDER BY s.id LIMIT 100"
        ),
        {"after": after},
    ).all():
        yield batch
        after = batch[-1].id


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        op.execute("UPDATE series SET id=id WHERE 1=0")
    op.add_column("series", sa.Column("volume", sa.String(100), nullable=True))
    op.add_column("series", sa.Column("volume_count", sa.Integer(), nullable=True))
    op.add_column("series", sa.Column("language", sa.String(100), nullable=True))
    for batch in _batches(db):
        changes = []
        for series_id, _, _, _, raw in batch:
            volume, count, language = _facts(raw)
            if (volume, count, language) != (None, None, None):
                changes.append(
                    {"id": series_id, "volume": volume, "total": count, "language": language}
                )
        if changes:
            db.execute(
                sa.text(
                    "UPDATE series SET volume=:volume, volume_count=:total, "
                    "language=:language WHERE id=:id"
                ),
                changes,
            )


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        op.execute("UPDATE series SET id=id WHERE 1=0")
    for batch in _batches(db):
        for _, volume, count, language, raw in batch:
            if (volume, count, language) != _facts(raw):
                raise RuntimeError(
                    "Downgrade would lose series publication facts. Restore the backup."
                )
    for name in ("language", "volume_count", "volume"):
        op.drop_column("series", name)

"""Store accepted universe pairs without changing snapshots or reading archives."""

import json
from itertools import batched

import sqlalchemy as sa

from alembic import op

revision = "h1d2ef056789"
down_revision = "g0c1def45678"
branch_labels = None
depends_on = None


def _valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 4096
        and value == value.strip()
        and value.isprintable()
    )


def _accepted(payload: str, issue_id: int) -> list[dict[str, object]]:
    snapshot = json.loads(payload)
    entries = snapshot.get("values", {}).get("universes")
    if entries is None or not any(
        origin.get("field") == "universes"
        and (origin.get("user_override") is True or origin.get("provider_managed") is True)
        for origin in snapshot.get("origins", [])
    ):
        return []
    error = f"Check saved universes for issue {issue_id} before upgrading."
    if not isinstance(entries, list) or not 1 <= len(entries) <= 128:
        raise ValueError(error)
    seen = set()
    rows = []
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.keys() - {"name", "designation"}:
            raise ValueError(error)
        name = entry.get("name")
        designation = entry.get("designation")
        if not _valid(name) or (designation is not None and not _valid(designation)):
            raise ValueError(error)
        key = (name.casefold(), (designation or "").casefold())
        if key in seen:
            raise ValueError(error)
        seen.add(key)
        rows.append(dict(issue_id=issue_id, position=position, name=name, designation=designation))
    return rows


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Include the new table in the rollback if a saved pair fails validation.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    universes = op.create_table(
        "issue_universes",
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
        sa.Column("name", sa.String(4096), nullable=False),
        sa.Column("designation", sa.String(4096)),
        sa.UniqueConstraint("issue_id", "position", name="uq_issue_universe_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_universe_position"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 4096", name="ck_issue_universe_name"),
        sa.CheckConstraint(
            "designation IS NULL OR length(designation) BETWEEN 1 AND 4096",
            name="ck_issue_universe_designation",
        ),
    )
    query = sa.text(
        """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND snapshot_json LIKE '%"universes"%'
           ORDER BY id LIMIT 50"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = (row for item in batch for row in _accepted(item.snapshot_json, item.issue_id))
        for chunk in batched(rows, 500):
            db.execute(universes.insert(), list(chunk))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_universes LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue universes. Restore the backup.")
    op.drop_table("issue_universes")

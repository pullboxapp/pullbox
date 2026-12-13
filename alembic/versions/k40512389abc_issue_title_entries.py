"""Keep accepted story and reprint titles separate from indexed contents."""

import json
from itertools import batched

import sqlalchemy as sa
from pydantic import TypeAdapter

from alembic import op
from pullbox.schemas.metadata_labels import MetronTitleList

revision = "k40512389abc"
down_revision = "j3f4012789ab"
branch_labels = None
depends_on = None

_TITLES: TypeAdapter[tuple[str, ...]] = TypeAdapter(MetronTitleList)


def _accepted(payload: str, issue_id: int) -> list[dict[str, object]]:
    snapshot = json.loads(payload)
    accepted = {
        origin["field"]
        for origin in snapshot.get("origins", [])
        if origin.get("user_override") is True or origin.get("provider_managed") is True
    }
    rows: list[dict[str, object]] = []
    for kind in ("story_titles", "reprints"):
        values = snapshot.get("values", {}).get(kind)
        if kind not in accepted or values is None:
            continue
        try:
            titles = _TITLES.validate_python(values)
        except ValueError:
            raise ValueError(f"Check saved {kind} for issue {issue_id} before upgrading.") from None
        rows.extend(
            dict(issue_id=issue_id, kind=kind, position=i, title=title)
            for i, title in enumerate(titles)
        )
    return rows


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Include table creation in the rollback if an accepted list is invalid.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    entries = op.create_table(
        "issue_title_entries",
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
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("title", sa.String(4096), nullable=False),
        sa.UniqueConstraint("issue_id", "kind", "position", name="uq_issue_title_entry_position"),
        sa.CheckConstraint(
            "kind IN ('story_titles', 'reprints')", name="ck_issue_title_entry_kind"
        ),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_title_entry_position"),
        sa.CheckConstraint("length(title) BETWEEN 1 AND 4096", name="ck_issue_title_entry_title"),
    )
    query = sa.text(
        """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND (snapshot_json LIKE '%"story_titles"%'
                              OR snapshot_json LIKE '%"reprints"%')
           ORDER BY id LIMIT 100"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = (row for item in batch for row in _accepted(item.snapshot_json, item.issue_id))
        for chunk in batched(rows, 500):
            db.execute(entries.insert(), list(chunk))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_title_entries LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue title entries. Restore the backup.")
    op.drop_table("issue_title_entries")

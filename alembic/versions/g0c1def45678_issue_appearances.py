"""Project accepted character, team and location lists without inferring provider IDs."""

import json
from itertools import batched

import sqlalchemy as sa

from alembic import op

revision = "g0c1def45678"
down_revision = "f9b0cdef3456"
branch_labels = None
depends_on = None


def _accepted(payload: str, issue: int) -> list[dict[str, object]]:
    snapshot = json.loads(payload)
    rows = []
    for kind in ("characters", "teams", "locations"):
        names = snapshot.get("values", {}).get(kind)
        if names is None or not any(
            origin.get("field") == kind
            and (origin.get("user_override") is True or origin.get("provider_managed") is True)
            for origin in snapshot.get("origins", [])
        ):
            continue
        if (
            not isinstance(names, list)
            or not 1 <= len(names) <= 128
            or any(
                not isinstance(name, str)
                or not 1 <= len(name) <= 255
                or not name.isprintable()
                or name != name.strip()
                or "," in name
                for name in names
            )
            or len({name.casefold() for name in names}) != len(names)
        ):
            raise ValueError(f"Check saved {kind} for issue {issue} before upgrading.")
        rows.extend(
            {"issue_id": issue, "kind": kind, "position": pos, "name": name}
            for pos, name in enumerate(names)
        )
    return rows


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Roll back the DDL too if an accepted list is invalid.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    appearances = op.create_table(
        "issue_appearances",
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
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("source", sa.String(32)),
        sa.Column("resource_id", sa.String(32)),
        sa.UniqueConstraint("issue_id", "kind", "position", name="uq_issue_appearance_position"),
        sa.UniqueConstraint("issue_id", "kind", "name", name="uq_issue_appearance_name"),
        sa.CheckConstraint(
            "kind IN ('characters','teams','locations')", name="ck_issue_appearance_kind"
        ),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_appearance_position"),
        sa.CheckConstraint(
            "(source IS NULL AND resource_id IS NULL) OR "
            "(source IS NOT NULL AND source IN ('comicvine_api','metron_api','gcd_local') "
            "AND resource_id IS NOT NULL AND length(resource_id) BETWEEN 1 AND 32)",
            name="ck_issue_appearance_resource",
        ),
    )
    op.create_index("ix_issue_appearances_kind_name", "issue_appearances", ["kind", "name"])
    op.create_index(
        "ix_issue_appearances_resource", "issue_appearances", ["source", "kind", "resource_id"]
    )
    query = sa.text(
        """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND (snapshot_json LIKE '%"characters"%' OR
           snapshot_json LIKE '%"teams"%' OR snapshot_json LIKE '%"locations"%')
           ORDER BY id LIMIT 100"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = (row for item in batch for row in _accepted(item.snapshot_json, item.issue_id))
        for chunk in batched(rows, 500):
            db.execute(appearances.insert(), list(chunk))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_appearances LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue appearances. Restore the backup.")
    op.drop_table("issue_appearances")

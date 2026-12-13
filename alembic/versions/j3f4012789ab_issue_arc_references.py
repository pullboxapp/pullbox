"""Store accepted arc tags without creating tracked memberships."""

import json
from itertools import batched

import sqlalchemy as sa

from alembic import op
from pullbox.schemas.metadata_issue_arcs import ARC_LIST

revision = "j3f4012789ab"
down_revision = "i2e3f016789a"
branch_labels = None
depends_on = None


def _accepted(payload: str, issue_id: int) -> list[dict[str, object]]:
    snapshot = json.loads(payload)
    entries = snapshot.get("values", {}).get("story_arcs")
    if entries is None or not any(
        origin.get("field") == "story_arcs"
        and (origin.get("user_override") is True or origin.get("provider_managed") is True)
        for origin in snapshot.get("origins", [])
    ):
        return []
    try:
        pairs = ARC_LIST.validate_python(entries)
    except ValueError:
        raise ValueError(
            f"Check saved arc references for issue {issue_id} before upgrading."
        ) from None
    return [
        dict(issue_id=issue_id, position=i, name=pair.name, arc_position=pair.position)
        for i, pair in enumerate(pairs)
    ]


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Start a transaction before DDL so invalid accepted entries roll back the table too.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    refs = op.create_table(
        "issue_arc_references",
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
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("arc_position", sa.BigInteger, nullable=True),
        sa.UniqueConstraint("issue_id", "position", name="uq_issue_arc_ref_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_arc_ref_position"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 500", name="ck_issue_arc_ref_name"),
        sa.CheckConstraint(
            "arc_position IS NULL OR arc_position BETWEEN 1 AND 9999999999",
            name="ck_issue_arc_ref_chapter",
        ),
    )
    query = sa.text(
        """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND snapshot_json LIKE '%"story_arcs"%'
           ORDER BY id LIMIT 100"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = (row for item in batch for row in _accepted(item.snapshot_json, item.issue_id))
        for chunk in batched(rows, 500):
            db.execute(refs.insert(), list(chunk))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_arc_references LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue arc references. Restore the backup.")
    op.drop_table("issue_arc_references")

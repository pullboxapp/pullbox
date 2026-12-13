"""Classify issue summaries only when the user chooses a type."""

import json

import sqlalchemy as sa

from alembic import op

revision = "s28d901a1234"
down_revision = "r17c890f0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    op.add_column(
        "issues",
        sa.Column(
            "description_kind",
            sa.String(12),
            sa.CheckConstraint(
                "description_kind IN ('synopsis', 'solicitation')",
                name="ck_issues_description_kind",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text("SELECT 1 FROM issues WHERE description_kind IS NOT NULL LIMIT 1")):
        raise RuntimeError("Downgrade would lose issue summary types. Restore the backup.")
    # Protected blanks are recorded in the baseline even when the column is null.
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
               WHERE snapshot_json LIKE '%"description_kind"%'"""
        )
    ):
        if any(o.get("field") == "description_kind" for o in json.loads(raw).get("origins", [])):
            raise RuntimeError("Downgrade would lose issue summary type metadata.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    op.drop_column("issues", "description_kind")

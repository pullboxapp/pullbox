"""Project accepted issue notes without reclassifying existing summaries."""

import json

import sqlalchemy as sa

from alembic import op

revision = "y2a34567cdef"
down_revision = "x1f23456bcde"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Include the new column and data projection in the same transaction.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("notes", sa.Text(), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND snapshot_json LIKE '%"notes"%'
               ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        for _, issue_id, payload in batch:
            snapshot = json.loads(payload)
            notes = snapshot.get("values", {}).get("notes")
            if notes is None or not any(
                origin.get("field") == "notes"
                and (origin.get("user_override") or origin.get("provider_managed"))
                for origin in snapshot.get("origins", [])
            ):
                continue
            if not isinstance(notes, str) or not 0 < len(notes) <= 4096 or "\x00" in notes:
                raise ValueError("Invalid saved issue notes. Review the metadata before upgrading.")
            db.execute(
                sa.text("UPDATE issues SET notes=:notes WHERE id=:issue"),
                {"notes": notes, "issue": issue_id},
            )


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM issues WHERE notes IS NOT NULL LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Downgrade would lose issue notes. Restore the backup.")
    op.drop_column("issues", "notes")

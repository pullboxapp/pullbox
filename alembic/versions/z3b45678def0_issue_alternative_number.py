"""Keep accepted alternative numbers separate from issue identity and crossovers."""

import json

import sqlalchemy as sa

from alembic import op

revision = "z3b45678def0"
down_revision = "y2a34567cdef"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Enclose the column and the projection in the same transaction.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("alternative_number", sa.String(255), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND snapshot_json LIKE '%"alternative_number"%'
               ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        for _, issue_id, payload in batch:
            snapshot = json.loads(payload)
            number = snapshot.get("values", {}).get("alternative_number")
            if number is None or not any(
                origin.get("field") == "alternative_number"
                and (origin.get("user_override") or origin.get("provider_managed"))
                for origin in snapshot.get("origins", [])
            ):
                continue
            if (
                not isinstance(number, str)
                or not 0 < len(number) <= 255
                or number != number.strip()
                or not number.isprintable()
            ):
                raise ValueError("Review invalid saved alternative issue numbers before upgrading.")
            db.execute(
                sa.text("UPDATE issues SET alternative_number=:number WHERE id=:issue"),
                {"number": number, "issue": issue_id},
            )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text("SELECT 1 FROM issues WHERE alternative_number IS NOT NULL LIMIT 1")
    ).first():
        raise RuntimeError("Downgrade would lose alternative issue numbers. Restore the backup.")
    op.drop_column("issues", "alternative_number")

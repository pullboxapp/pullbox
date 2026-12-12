"""Store approved ComicInfo crossover details apart from issue identities."""

import json

import sqlalchemy as sa

from alembic import op

revision = "d7f89abc1234"
down_revision = "c6e789ab0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Begin a transaction before ALTER TABLE so a bad baseline rolls back all three columns.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("alternate_series", sa.String(255), nullable=True))
    op.add_column("issues", sa.Column("alternate_number", sa.String(255), nullable=True))
    op.add_column("issues", sa.Column("alternate_count", sa.Integer(), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND (snapshot_json LIKE '%"alternate_series"%'
                                  OR snapshot_json LIKE '%"alternate_number"%'
                                  OR snapshot_json LIKE '%"alternate_count"%')
               ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        for _, issue_id, payload in batch:
            snapshot = json.loads(payload)
            accepted = {
                origin["field"]
                for origin in snapshot.get("origins", [])
                if origin.get("user_override") is True or origin.get("provider_managed") is True
            }
            values = snapshot.get("values", {})
            series = values.get("alternate_series") if "alternate_series" in accepted else None
            number = values.get("alternate_number") if "alternate_number" in accepted else None
            count = values.get("alternate_count") if "alternate_count" in accepted else None
            if series is None and number is None and count is None:
                continue
            for label in (series, number):
                if label is not None and (
                    not isinstance(label, str)
                    or not 0 < len(label) <= 255
                    or not label.isprintable()
                    or label.strip() != label
                ):
                    raise ValueError(
                        "Check the saved crossover series and position before upgrading."
                    )
            if count is not None and (type(count) is not int or not -1 <= count <= 2147483647):
                raise ValueError("Check the saved crossover total before upgrading.")
            db.execute(
                sa.text(
                    "UPDATE issues SET alternate_series=:series, alternate_number=:number, "
                    "alternate_count=:count WHERE id=:issue"
                ),
                {"issue": issue_id, "series": series, "number": number, "count": count},
            )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM issues WHERE alternate_series IS NOT NULL "
            "OR alternate_number IS NOT NULL OR alternate_count IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose crossover details. Restore the backup.")
    op.drop_column("issues", "alternate_count")
    op.drop_column("issues", "alternate_number")
    op.drop_column("issues", "alternate_series")

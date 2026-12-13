"""Project accepted ComicInfo series groups in the user's saved order."""

import json

import sqlalchemy as sa

from alembic import op

revision = "e8a9bcde2345"
down_revision = "d7f89abc1234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Include the table creation in the transaction if a saved list is malformed.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    groups = op.create_table(
        "issue_series_groups",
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
        sa.Column("name", sa.String(255), nullable=False),
        sa.UniqueConstraint("issue_id", "position", name="uq_issue_series_group_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_series_group_position"),
    )
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND snapshot_json LIKE '%"series_groups"%'
               ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        rows = []
        for _, issue_id, payload in batch:
            snapshot = json.loads(payload)
            names = snapshot.get("values", {}).get("series_groups")
            if names is None or not any(
                origin.get("field") == "series_groups"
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
                raise ValueError("Check the saved series groups before upgrading.")
            rows.extend(
                {"issue_id": issue_id, "position": pos, "name": name}
                for pos, name in enumerate(names)
            )
        if rows:
            db.execute(groups.insert(), rows)


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_series_groups LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose series groups. Restore the backup.")
    op.drop_table("issue_series_groups")

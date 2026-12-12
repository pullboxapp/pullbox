"""Store accepted ComicInfo featured names and reviews independently of the cast and summary."""

import json

import sqlalchemy as sa

from alembic import op

revision = "b5d6789af012"
down_revision = "a4c56789ef01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Start the transaction before either ALTER TABLE.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("main_character_or_team", sa.String(255), nullable=True))
    op.add_column("issues", sa.Column("review", sa.Text(), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND (snapshot_json LIKE '%"main_character_or_team"%'
                                  OR snapshot_json LIKE '%"review"%')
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
                if origin.get("user_override") or origin.get("provider_managed")
            }
            values = snapshot.get("values", {})
            name = (
                values.get("main_character_or_team")
                if "main_character_or_team" in accepted
                else None
            )
            review = values.get("review") if "review" in accepted else None
            if name is None and review is None:
                continue
            if name is not None and (
                not isinstance(name, str)
                or not 0 < len(name) <= 255
                or not name.isprintable()
                or name != name.strip()
            ):
                raise ValueError("Check the saved main character or team before upgrading.")
            if review is not None and (
                not isinstance(review, str)
                or not 0 < len(review) <= 20000
                or review != review.strip()
                or "\x00" in review
            ):
                raise ValueError("Check the saved review before upgrading.")
            db.execute(
                sa.text(
                    "UPDATE issues SET main_character_or_team=:name, review=:review WHERE id=:issue"
                ),
                {"issue": issue_id, "name": name, "review": review},
            )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM issues WHERE main_character_or_team IS NOT NULL "
            "OR review IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose ComicInfo text. Restore the backup.")
    op.drop_column("issues", "review")
    op.drop_column("issues", "main_character_or_team")

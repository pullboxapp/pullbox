"""Project accepted ComicInfo flags without inferring values from other fields."""

import json

import sqlalchemy as sa

from alembic import op

revision = "c6e789ab0123"
down_revision = "b5d6789af012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Start the transaction before either ALTER TABLE.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("black_and_white", sa.String(7), nullable=True))
    op.add_column("issues", sa.Column("manga", sa.String(17), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND (snapshot_json LIKE '%"black_and_white"%'
                                  OR snapshot_json LIKE '%"manga"%')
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
            color = values.get("black_and_white") if "black_and_white" in accepted else None
            manga = values.get("manga") if "manga" in accepted else None
            if color is None and manga is None:
                continue
            states = (None, "Unknown", "No", "Yes")
            if color not in states or manga not in (*states, "YesAndRightToLeft"):
                raise ValueError("Check the saved ComicInfo flags before upgrading.")
            db.execute(
                sa.text("UPDATE issues SET black_and_white=:color, manga=:manga WHERE id=:issue"),
                {"issue": issue_id, "color": color, "manga": manga},
            )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM issues WHERE black_and_white IS NOT NULL OR manga IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose ComicInfo flags. Restore the backup.")
    op.drop_column("issues", "manga")
    op.drop_column("issues", "black_and_white")

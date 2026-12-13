"""Allow issue keywords without conflating them with XML tags or genres."""

import json

import sqlalchemy as sa

from alembic import op

revision = "m627345abcde"
down_revision = "l5162349abcd"
branch_labels = None
depends_on = None


def _replace_check(condition: str) -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Keep the batch copy and replacement atomic under SQLite's legacy driver.
        db.execute(sa.text("UPDATE issue_labels SET id=id WHERE 1=0"))
    with op.batch_alter_table("issue_labels") as batch:
        batch.drop_constraint("ck_issue_label_kind", type_="check")
        batch.create_check_constraint("ck_issue_label_kind", condition)


def upgrade() -> None:
    _replace_check("kind IN ('tags', 'genres', 'keywords')")


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text("SELECT 1 FROM issue_labels WHERE kind='keywords' LIMIT 1")):
        raise RuntimeError("Downgrade would lose issue keywords. Restore the backup.")
    # A protected clear has an origin even though it no longer has label rows.
    for raw in db.scalars(
        sa.text(
            """SELECT snapshot_json FROM issue_metadata_baselines
               WHERE snapshot_json LIKE '%"keywords"%'"""
        )
    ):
        if any(o.get("field") == "keywords" for o in json.loads(raw).get("origins", [])):
            raise RuntimeError(
                "Downgrade would lose issue keywords protection. Restore the backup."
            )
    _replace_check("kind IN ('tags', 'genres')")

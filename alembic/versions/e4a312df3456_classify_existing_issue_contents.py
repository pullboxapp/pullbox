"""Classify older GCD entries and correct remastered LOCG stories."""

import sqlalchemy as sa

from alembic import op

revision = "e4a312df3456"
down_revision = "d39201cf2345"
branch_labels = None
depends_on = None


def upgrade() -> None:
    entries = sa.table(
        "issue_contents", sa.column("source"), sa.column("content_type"), sa.column("content_kind")
    )
    kind = entries.c.content_kind
    label = sa.func.lower(entries.c.content_type)
    op.execute(
        entries.update()
        .where(entries.c.source == "gcd_local", kind.is_(None))
        .values(
            content_kind=sa.case(
                (label.in_(("comic story", "story", "text story", "prose")), "story"),
                else_="supplement",
            )
        )
    )
    op.execute(
        entries.update()
        .where(
            entries.c.source == "locg",
            label == "story (recolor / remaster)",
            sa.or_(kind.is_(None), kind == "supplement"),
        )
        .values(content_kind="story")
    )


def downgrade() -> None:
    # The preceding schema accepts these classifications. Clearing them would
    # also remove valid provider observations made after the upgrade.
    pass

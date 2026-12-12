"""Project accepted issue labels without inferring collection or series identity."""

import json

import sqlalchemy as sa

from alembic import op

revision = "a4c56789ef01"
down_revision = "z3b45678def0"
branch_labels = None
depends_on = None

_LABELS = ("collection_title", "manga_volume")


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Enclose both columns and the projection in one transaction.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    for field in _LABELS:
        op.add_column("issues", sa.Column(field, sa.String(4096), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND (snapshot_json LIKE '%"collection_title"%'
                                  OR snapshot_json LIKE '%"manga_volume"%')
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
                if origin.get("field") in _LABELS
                and (origin.get("user_override") or origin.get("provider_managed"))
            }
            labels = {}
            for field in accepted:
                value = snapshot.get("values", {}).get(field)
                if value is None:
                    continue
                if (
                    not isinstance(value, str)
                    or not 0 < len(value) <= 4096
                    or value != value.strip()
                    or not value.isprintable()
                ):
                    raise ValueError("Review invalid saved edition labels before upgrading.")
                labels[field] = value
            if labels:
                db.execute(
                    sa.text(
                        "UPDATE issues SET collection_title=:collection_title, "
                        "manga_volume=:manga_volume WHERE id=:issue"
                    ),
                    {
                        "issue": issue_id,
                        "collection_title": labels.get("collection_title"),
                        "manga_volume": labels.get("manga_volume"),
                    },
                )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text(
            "SELECT 1 FROM issues WHERE collection_title IS NOT NULL "
            "OR manga_volume IS NOT NULL LIMIT 1"
        )
    ).first():
        raise RuntimeError("Downgrade would lose issue edition labels. Restore the backup.")
    for field in reversed(_LABELS):
        op.drop_column("issues", field)

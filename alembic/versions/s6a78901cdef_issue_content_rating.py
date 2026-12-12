"""Keep accepted content ratings separate from their paired XML projection."""

import json

import sqlalchemy as sa

from alembic import op

revision = "s6a78901cdef"
down_revision = "r5f67890bcde"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Enter the SQLite write transaction before either ALTER, even on an empty DB.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    op.add_column("issues", sa.Column("content_rating", sa.String(128), nullable=True))
    op.add_column("issues", sa.Column("age_classification", sa.String(32), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            "SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines "
            "WHERE id > :after AND snapshot_json LIKE :key ORDER BY id LIMIT 32"
        ),
        {"after": after, "key": '%"age_rating"%'},
    ).all():
        for after, issue_id, payload in batch:
            snapshot = json.loads(payload)
            values = snapshot["values"]
            origins = snapshot.get("origins", [])
            ratings = [item for item in origins if item["field"] == "age_rating"]
            if not ratings:
                continue
            if (
                len(ratings) != 1
                or snapshot.get("schema_version", 1) != 1
                or snapshot.get("entity_kind") != "issue"
                or "content_rating" in values
                or any(item["field"] == "content_rating" for item in origins)
            ):
                raise RuntimeError(f"Review conflicting content rating for issue {issue_id}")
            origin = ratings[0]
            if (
                origin.get("user_override") is not True
                and origin.get("provider_managed") is not True
            ):
                continue  # Embedded evidence alone is not a library decision.
            label = values.get("age_rating")
            if label is not None:
                if label not in ("Unknown", "Teen", "Everyone"):
                    raise RuntimeError(f"Review unknown legacy content rating for issue {issue_id}")
                values["content_rating"] = {"label": label}
                db.execute(
                    sa.text(
                        "UPDATE issues SET content_rating=:label, "
                        "age_classification=:classification "
                        "WHERE id=:issue_id"
                    ),
                    {
                        "label": label,
                        "classification": None if label == "Unknown" else label,
                        "issue_id": issue_id,
                    },
                )
            # A protected clear is just as intentional as a protected value.
            origins.append({**origin, "field": "content_rating"})
            db.execute(
                sa.text(
                    "UPDATE issue_metadata_baselines SET snapshot_json=:payload, "
                    "revision=revision+1, updated_at=CURRENT_TIMESTAMP WHERE id=:row_id"
                ),
                {
                    "payload": json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                    "row_id": after,
                },
            )


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.execute(
            sa.text(
                "SELECT 1 FROM issues WHERE content_rating IS NOT NULL "
                "OR age_classification IS NOT NULL LIMIT 1"
            )
        ).first()
        or db.execute(
            sa.text("SELECT 1 FROM issue_metadata_baselines WHERE snapshot_json LIKE :key LIMIT 1"),
            {"key": '%"content_rating"%'},
        ).first()
    ):
        raise RuntimeError(
            "Downgrade would lose content rating values or locks. Restore the pre-upgrade backup."
        )
    op.drop_column("issues", "age_classification")
    op.drop_column("issues", "content_rating")

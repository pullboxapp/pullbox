"""Project accepted imprint names under the issue's publisher; keep frequency literal."""

import json

import sqlalchemy as sa

from alembic import op

revision = "x1f23456bcde"
down_revision = "w0e12345abcd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    imprints = op.create_table(
        "imprints",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "publisher_id",
            sa.Integer,
            sa.ForeignKey("publishers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.UniqueConstraint("publisher_id", "name", name="uq_imprint_publisher_name"),
    )
    # An inline nullable reference avoids rebuilding SQLite's heavily referenced issues table.
    op.execute(
        "ALTER TABLE issues ADD COLUMN imprint_id INTEGER "
        "REFERENCES imprints(id) ON DELETE SET NULL"
    )
    op.create_index("ix_issues_imprint_id", "issues", ["imprint_id"])
    op.add_column("issues", sa.Column("publication_frequency", sa.String(255), nullable=True))
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT b.id, b.issue_id, s.publisher_id, b.snapshot_json
               FROM issue_metadata_baselines b
               JOIN issues i ON i.id=b.issue_id JOIN series s ON s.id=i.series_id
               WHERE b.id>:after AND s.publisher_id IS NOT NULL
               AND b.snapshot_json LIKE '%"imprint"%' ORDER BY b.id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        for _, issue_id, publisher_id, payload in batch:
            snapshot = json.loads(payload)
            name = snapshot.get("values", {}).get("imprint")
            if not name or not any(
                origin.get("field") == "imprint"
                and (
                    origin.get("user_override")
                    or origin.get("provider_managed")
                    or origin.get("source")
                    or origin.get("copied_from")
                )
                for origin in snapshot.get("origins", [])
            ):
                continue
            if (
                not isinstance(name, str)
                or len(name) > 255
                or not name.isprintable()
                or name.strip() != name
            ):
                raise ValueError(
                    "Invalid saved issue imprint. Review the metadata before upgrading."
                )
            imprint_id = db.scalar(
                sa.select(imprints.c.id).where(
                    imprints.c.publisher_id == publisher_id, imprints.c.name == name
                )
            )
            if imprint_id is None:
                imprint_id = db.execute(
                    imprints.insert().values(publisher_id=publisher_id, name=name)
                ).inserted_primary_key[0]
            db.execute(
                sa.text("UPDATE issues SET imprint_id=:imprint WHERE id=:issue"),
                {"imprint": imprint_id, "issue": issue_id},
            )


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.execute(sa.text("SELECT 1 FROM imprints LIMIT 1")).first()
        or db.execute(
            sa.text("SELECT 1 FROM issues WHERE publication_frequency IS NOT NULL LIMIT 1")
        ).first()
    ):
        raise RuntimeError(
            "Downgrade would lose imprints or publication frequencies. Restore the backup."
        )
    op.drop_index("ix_issues_imprint_id", table_name="issues")
    op.drop_column("issues", "imprint_id")
    op.drop_column("issues", "publication_frequency")
    op.drop_table("imprints")

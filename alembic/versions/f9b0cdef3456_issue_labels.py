"""Project saved tags and genres without reading or modifying any comics."""

import json
from itertools import batched

import sqlalchemy as sa

from alembic import op

revision = "f9b0cdef3456"
down_revision = "e8a9bcde2345"
branch_labels = None
depends_on = None


def _base_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _accepted(payload: str, issue_id: int) -> list[tuple[int, str, int, str]]:
    snapshot = json.loads(payload)
    rows = []
    for kind in ("tags", "genres"):
        names = snapshot.get("values", {}).get(kind)
        if names is None or not any(
            origin.get("field") == kind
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
            raise ValueError(f"Check saved {kind} for issue {issue_id} before upgrading.")
        rows.extend((issue_id, kind, pos, name) for pos, name in enumerate(names))
    return rows


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Keep DDL transactional if a saved list fails validation.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    names = op.create_table(
        "issue_label_names",
        *_base_columns(),
        sa.Column("name", sa.String(255), unique=True, nullable=False),
    )
    links = op.create_table(
        "issue_labels",
        *_base_columns(),
        sa.Column(
            "issue_id", sa.Integer, sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column(
            "label_id",
            sa.Integer,
            sa.ForeignKey("issue_label_names.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.UniqueConstraint("issue_id", "kind", "position", name="uq_issue_label_position"),
        sa.UniqueConstraint("issue_id", "kind", "label_id", name="uq_issue_label_name"),
        sa.CheckConstraint("kind IN ('tags', 'genres')", name="ck_issue_label_kind"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_label_position"),
    )
    op.create_index("ix_issue_labels_label_kind", "issue_labels", ["label_id", "kind"])
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
               WHERE id>:after AND
                 (snapshot_json LIKE '%"tags"%' OR snapshot_json LIKE '%"genres"%')
               ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        rows = [row for _, issue, payload in batch for row in _accepted(payload, issue)]
        if not rows:
            continue
        ids = {}
        for labels in batched(sorted({row[3] for row in rows}), 500):
            query = sa.select(names.c.name, names.c.id).where(names.c.name.in_(labels))
            ids.update(db.execute(query).all())
            missing = [{"name": name} for name in labels if name not in ids]
            if missing:
                db.execute(names.insert(), missing)
                ids.update(db.execute(query).all())
        db.execute(
            links.insert(),
            [
                {"issue_id": issue, "kind": kind, "position": pos, "label_id": ids[name]}
                for issue, kind, pos, name in rows
            ],
        )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_labels LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue labels. Restore the backup.")
    op.drop_table("issue_labels")
    op.drop_table("issue_label_names")

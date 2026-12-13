"""Project accepted issue references and preserve the optional primary flag."""

import json
from itertools import batched

import sqlalchemy as sa

from alembic import op
from pullbox.schemas.metadata_issue_links import LINKS

revision = "i2e3f016789a"
down_revision = "h1d2ef056789"
branch_labels = None
depends_on = None


def _accepted(payload: str, issue_id: int) -> list[dict[str, object]]:
    snapshot = json.loads(payload)
    entries = snapshot.get("values", {}).get("web_links")
    if entries is None or not any(
        origin.get("field") == "web_links"
        and (origin.get("user_override") is True or origin.get("provider_managed") is True)
        for origin in snapshot.get("origins", [])
    ):
        return []
    try:
        # Apply the same public-reference and provider-identity guards as the editor.
        links = LINKS.validate_python(entries)
    except ValueError:
        raise ValueError(
            f"Check saved reference links for issue {issue_id} before upgrading."
        ) from None
    return [
        dict(issue_id=issue_id, position=pos, url=link.url, is_primary=link.primary)
        for pos, link in enumerate(links)
    ]


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Include the DDL in the rollback if a saved reference fails validation.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    links = op.create_table(
        "issue_links",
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
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column(
            "is_primary",
            sa.Boolean(create_constraint=True, name="ck_issue_link_primary"),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.UniqueConstraint("issue_id", "position", name="uq_issue_link_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_link_position"),
        sa.CheckConstraint("length(url) BETWEEN 1 AND 2048", name="ck_issue_link_url"),
    )
    op.create_index(
        "uq_issue_links_primary",
        "issue_links",
        ["issue_id"],
        unique=True,
        sqlite_where=sa.text("is_primary = 1"),
        postgresql_where=sa.text("is_primary"),
    )
    query = sa.text(
        """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND snapshot_json LIKE '%"web_links"%'
           ORDER BY id LIMIT 100"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = (row for item in batch for row in _accepted(item.snapshot_json, item.issue_id))
        for chunk in batched(rows, 500):
            db.execute(links.insert(), list(chunk))


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_links LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue reference links. Restore the backup.")
    op.drop_table("issue_links")

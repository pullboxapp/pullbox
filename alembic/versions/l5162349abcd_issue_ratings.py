"""Store selected community scores without inferring votes from comic files."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa

from alembic import op
from pullbox.core.issue_community_rating import shared_score

revision = "l5162349abcd"
down_revision = "k40512389abc"
branch_labels = None
depends_on = None


def _accepted(payload: str, issue_id: int) -> dict[str, object] | None:
    snapshot = json.loads(payload)
    raw = snapshot.get("values", {}).get("community_rating")
    if raw is None:
        return None
    for origin in snapshot.get("origins", []):
        if origin.get("field") != "community_rating" or not (
            origin.get("user_override") is True or origin.get("provider_managed") is True
        ):
            continue
        score = shared_score(raw)
        try:
            observed = datetime.fromisoformat(origin["observed_at"])
            if score is None or observed.tzinfo is None:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ValueError(
                f"Check the community rating on issue {issue_id} before upgrading."
            ) from None
        return dict(
            issue_id=issue_id,
            source=origin.get("copied_from") or "custom",
            score_hundredths=int(Decimal(score) * 100),
            scale_max=5,
            observed_at=observed.astimezone(UTC),
            selected=True,
        )
    return None


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        # Roll back DDL too if an accepted score cannot be represented exactly.
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    ratings = op.create_table(
        "issue_ratings",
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
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("score_hundredths", sa.Integer, nullable=False),
        sa.Column("scale_max", sa.Integer, nullable=False),
        sa.Column("vote_count", sa.Integer, nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "selected",
            sa.Boolean(create_constraint=True, name="ck_issue_rating_selected"),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.UniqueConstraint("issue_id", "source", name="uq_issue_rating_source"),
        sa.CheckConstraint("length(source) BETWEEN 1 AND 32", name="ck_issue_rating_source"),
        sa.CheckConstraint(
            "scale_max = 5 AND score_hundredths BETWEEN 0 AND 500", name="ck_issue_rating_score"
        ),
        sa.CheckConstraint(
            "vote_count IS NULL OR (source = 'MetronInfo.xml' AND vote_count > 0)",
            name="ck_issue_rating_votes",
        ),
    )
    op.create_index(
        "uq_issue_rating_selected",
        "issue_ratings",
        ["issue_id"],
        unique=True,
        sqlite_where=sa.text("selected = 1"),
        postgresql_where=sa.text("selected"),
    )
    query = sa.text(
        """SELECT id,issue_id,snapshot_json FROM issue_metadata_baselines
           WHERE id>:after AND snapshot_json LIKE '%"community_rating"%'
           ORDER BY id LIMIT 100"""
    )
    after = 0
    while batch := db.execute(query, {"after": after}).all():
        after = batch[-1].id
        rows = [_accepted(item.snapshot_json, item.issue_id) for item in batch]
        if scores := [row for row in rows if row is not None]:
            db.execute(ratings.insert(), scores)


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_ratings LIMIT 1")).first():
        raise RuntimeError("Downgrade would lose issue community ratings. Restore the backup.")
    op.drop_table("issue_ratings")

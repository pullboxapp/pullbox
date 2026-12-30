"""Preserve explicit per-issue decisions independently of Intervention History."""

import hashlib

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from alembic import op

revision = "b71645cd6789"
down_revision = "a60534bc5678"
branch_labels = None
depends_on = None


def upgrade() -> None:
    decisions = op.create_table(
        "intervention_decisions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("release_title", sa.String(500)),
        sa.Column("title_key", sa.String(64)),
        sa.Column(
            "direct_attempt_id",
            sa.Integer(),
            sa.ForeignKey("direct_acquisition_attempts.id", ondelete="CASCADE"),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("issue_id", "title_key", name="uq_intervention_issue_title"),
        sa.UniqueConstraint("direct_attempt_id", name="uq_intervention_attempt"),
        sa.CheckConstraint(
            "(direct_attempt_id IS NULL AND release_title IS NOT NULL AND title_key IS NOT NULL)"
            " OR (direct_attempt_id IS NOT NULL AND release_title IS NULL AND title_key IS NULL)",
            name="ck_intervention_decision_kind",
        ),
        sqlite_autoincrement=True,
    )
    # A legacy 'rejected' status alone can also describe a dismissed recovery.
    reviews = sa.table(
        "pending_matches",
        sa.column("id"),
        sa.column("issue_id"),
        sa.column("release_title"),
        sa.column("status"),
        sa.column("match_details", sa.JSON()),
        sa.column("resolved_at", sa.DateTime(timezone=True)),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    conn = op.get_bind()
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    rows = conn.execute(
        sa.select(reviews).where(reviews.c.status == "rejected").order_by(reviews.c.id)
    )
    for batch in rows.mappings().partitions(100):
        values = []
        for row in batch:
            details = row["match_details"]
            if (
                not isinstance(details, dict)
                or details.get("resolution_reason") != "match_rejected"
            ):
                continue
            normalized = " ".join(row["release_title"].lower().split())
            values.append(
                dict(
                    issue_id=row["issue_id"],
                    release_title=row["release_title"],
                    title_key=hashlib.sha256(normalized.encode()).hexdigest(),
                    created_at=row["resolved_at"] or row["created_at"],
                )
            )
        if values:
            conn.execute(insert(decisions).values(values).on_conflict_do_nothing())


def downgrade() -> None:
    # Cleared history cannot be reconstructed from the minimal decision keys.
    op.drop_table("intervention_decisions")

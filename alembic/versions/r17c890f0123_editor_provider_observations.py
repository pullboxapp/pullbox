"""Retain issue and arc editor comparisons separately from accepted metadata."""

import sqlalchemy as sa

from alembic import op

revision = "r17c890f0123"
down_revision = "q06b789ef012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    for kind in ("issue", "story_arc"):
        parent = []
        if kind == "issue":
            parent = [
                sa.Column(
                    "parent_id",
                    sa.Integer(),
                    sa.ForeignKey("series_external_identities.id", ondelete="CASCADE"),
                    nullable=False,
                ),
                sa.Column("parent_revision", sa.Integer(), nullable=False),
            ]
        op.create_table(
            f"{kind}_provider_observations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "identity_id",
                sa.Integer(),
                sa.ForeignKey(f"{kind}_external_identities.id", ondelete="CASCADE"),
                nullable=False,
            ),
            *parent,
            sa.Column("source", sa.String(50), nullable=False),
            sa.Column("identity_revision", sa.Integer(), nullable=False),
            sa.Column("values_json", sa.JSON(), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint("identity_id", "source", name=f"uq_{kind}_provider_observation"),
        )
    op.create_index(
        "ix_issue_provider_observations_parent_id", "issue_provider_observations", ["parent_id"]
    )


def downgrade() -> None:
    # Only reproducible provider choices are removed, never accepted library values.
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issues SET id=id WHERE 1=0")
    op.drop_table("story_arc_provider_observations")
    op.drop_table("issue_provider_observations")

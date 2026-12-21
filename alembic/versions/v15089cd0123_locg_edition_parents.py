"""Index shared, non-owning LOCG catalog references for verified editions."""

import sqlalchemy as sa

from alembic import op

revision = "v15089cd0123"
down_revision = "u04978bc9012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "locg_edition_parents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "issue_identity_id",
            sa.Integer(),
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "confirmation_id",
            sa.Integer(),
            sa.ForeignKey("issue_identity_events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("identity_revision", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("parent_external_id", sa.String(255), nullable=False),
        sa.Column("slug", sa.String(200)),
        sa.Column("overview", sa.JSON()),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("issue_identity_id", name="uq_locg_edition_owner"),
    )
    op.create_index("ix_locg_edition_parent", "locg_edition_parents", ["parent_external_id"])


def downgrade() -> None:
    op.drop_table("locg_edition_parents")

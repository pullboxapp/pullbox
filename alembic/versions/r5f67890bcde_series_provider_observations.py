"""Keep the latest comparison values independently of short-lived API responses."""

import sqlalchemy as sa

from alembic import op

revision = "r5f67890bcde"
down_revision = "q4e56789abcd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "series_provider_observations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "identity_id",
            sa.Integer(),
            sa.ForeignKey("series_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("values_json", sa.JSON(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("identity_id", name="uq_series_provider_observations_identity"),
    )


def downgrade() -> None:
    op.drop_table("series_provider_observations")

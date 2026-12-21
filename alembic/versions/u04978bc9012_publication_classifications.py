"""Keep verified provider classification independent of legacy organization types."""

import sqlalchemy as sa

from alembic import op

revision = "u04978bc9012"
down_revision = "t93867ab8901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_classifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "series_identity_id",
            sa.Integer(),
            sa.ForeignKey("series_external_identities.id", ondelete="CASCADE"),
        ),
        sa.Column(
            "issue_identity_id",
            sa.Integer(),
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
        ),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("identity_revision", sa.Integer(), nullable=False),
        sa.Column("publication_type", sa.String(32)),
        sa.Column("publishing_format", sa.String(32)),
        sa.Column("issue_designation", sa.String(32)),
        sa.Column("edition_types", sa.JSON(), nullable=False),
        sa.Column("binding", sa.String(32)),
        sa.Column("construction", sa.String(32)),
        sa.Column("volume_designation", sa.String(16)),
        sa.Column("volume_number", sa.Integer()),
        sa.Column("raw_labels", sa.JSON(), nullable=False),
        sa.CheckConstraint(
            "(series_identity_id IS NULL) <> (issue_identity_id IS NULL)",
            name="ck_publication_owner",
        ),
        sa.CheckConstraint(
            "(volume_designation IS NULL AND volume_number IS NULL) OR "
            "(volume_designation IS NOT NULL AND volume_number IS NOT NULL AND volume_number > 0)",
            name="ck_publication_ordinal",
        ),
        sa.UniqueConstraint("series_identity_id", "source", name="uq_publication_series"),
        sa.UniqueConstraint("issue_identity_id", "source", name="uq_publication_issue"),
    )


def downgrade() -> None:
    op.drop_table("publication_classifications")

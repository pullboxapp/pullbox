"""Persistent issue covers and their provider evidence. Backfilled in batches at startup."""

import sqlalchemy as sa

from alembic import op

revision = "o4e312bc3456"
down_revision = "n3d201ab2345"
branch_labels = None
depends_on = None


def _common():
    return (
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def upgrade() -> None:
    op.create_table(
        "issue_variants",
        sa.Column(
            "issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("variant_key", sa.String(32), nullable=False),
        sa.Column("name", sa.String(1024), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("designation", sa.String(255)),
        sa.Column("is_reprint", sa.Boolean(), nullable=False),
        sa.Column("printing", sa.Integer()),
        sa.Column("ratio", sa.String(255)),
        sa.Column("finish", sa.String(64)),
        sa.Column("treatment", sa.String(128)),
        *_common(),
        sa.UniqueConstraint("issue_id", "variant_key", name="uq_issue_variant_key"),
        sa.CheckConstraint("printing IS NULL OR printing > 0", name="ck_issue_variant_printing"),
        sa.CheckConstraint(
            "variant_key <> 'primary' OR (NOT is_reprint AND category = 'primary')",
            name="ck_issue_variant_primary",
        ),
    )
    op.create_table(
        "issue_variant_sources",
        sa.Column(
            "variant_id",
            sa.Integer(),
            sa.ForeignKey("issue_variants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "identity_id",
            sa.Integer(),
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
        ),
        sa.Column(
            "listing_id", sa.Integer(), sa.ForeignKey("issue_cover_listings.id", ondelete="CASCADE")
        ),
        *_common(),
        sa.UniqueConstraint("identity_id", name="uq_issue_variant_base"),
        sa.UniqueConstraint("listing_id", name="uq_issue_variant_listing"),
        sa.CheckConstraint(
            "(identity_id IS NULL) <> (listing_id IS NULL)", name="ck_issue_variant_evidence"
        ),
    )
    op.create_index("ix_issue_variant_sources_variant", "issue_variant_sources", ["variant_id"])


def downgrade() -> None:
    op.drop_table("issue_variant_sources")
    op.drop_table("issue_variants")

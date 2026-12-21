"""Source-specific cover billing and observed identifiers."""

import sqlalchemy as sa

from alembic import op

revision = "p5f423cd4567"
down_revision = "o4e312bc3456"
branch_labels = None
depends_on = None


def _common():
    return (
        sa.Column(
            "source_id",
            sa.Integer(),
            sa.ForeignKey("issue_variant_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def upgrade() -> None:
    op.add_column("issue_cover_listings", sa.Column("isbn", sa.String(255)))
    op.add_column("issue_variant_sources", sa.Column("indexed_at", sa.DateTime(timezone=True)))
    op.create_table(
        "issue_variant_identifiers",
        *_common(),
        sa.Column("scheme", sa.String(8), nullable=False),
        sa.Column("literal", sa.String(255), nullable=False),
        sa.Column("normalized", sa.String(255), nullable=False),
        sa.Column("supplement", sa.String(5)),
        sa.UniqueConstraint("source_id", "source", "scheme", name="uq_variant_code"),
        sa.CheckConstraint("scheme IN ('isbn','upc','gtin','sku')", name="ck_variant_code"),
        sa.CheckConstraint(
            "supplement IS NULL OR (scheme = 'upc' AND length(supplement) IN (2,5))",
            name="ck_variant_supplement",
        ),
    )
    op.create_index(
        "ix_variant_code_lookup",
        "issue_variant_identifiers",
        ["scheme", "normalized", "supplement"],
    )
    op.create_table(
        "issue_variant_credits",
        *_common(),
        sa.Column(
            "profile_id",
            sa.Integer(),
            sa.ForeignKey("creator_profiles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("credit_key", sa.String(64), nullable=False),
        sa.Column("content_external_id", sa.String(255)),
        sa.Column("credit_id", sa.String(32)),
        sa.Column("name_id", sa.String(32)),
        sa.Column("role_id", sa.String(32)),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("credited_as", sa.String(255), nullable=False),
        sa.Column("role", sa.String(100), nullable=False),
        sa.Column("raw_role", sa.String(100), nullable=False),
        sa.UniqueConstraint("source_id", "source", "credit_key", name="uq_variant_credit"),
    )
    op.create_index("ix_variant_credit_profile", "issue_variant_credits", ["profile_id"])


def downgrade() -> None:
    op.drop_table("issue_variant_credits")
    op.drop_table("issue_variant_identifiers")
    op.drop_column("issue_variant_sources", "indexed_at")
    op.drop_column("issue_cover_listings", "isbn")

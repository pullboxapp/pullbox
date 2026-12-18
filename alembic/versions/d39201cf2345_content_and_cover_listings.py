"""Retain classified issue contents and provider cover catalogues without inferring ownership."""

import sqlalchemy as sa

from alembic import op

revision = "d39201cf2345"
down_revision = "c28190be1234"
branch_labels = None
depends_on = None

_ADDITIONS = {
    "issue_contents": {"content_kind": 24, "related_issue_external_id": 255},
    "content_credits": {"linked_person_id": 255, "credit_scope": 24},
    "content_appearances": {"alternate_name": 255, "resource_url": 2048, "image_url": 2048},
}


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    for table, columns in _ADDITIONS.items():
        for name, size in columns.items():
            op.add_column(table, sa.Column(name, sa.String(size), nullable=True))
    op.create_table(
        "issue_cover_listings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "identity_id",
            sa.Integer,
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("listing_key", sa.String(100), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("name", sa.String(1024), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.Column("original_group", sa.String(255), nullable=True),
        sa.Column("resource_url", sa.String(2048), nullable=True),
        sa.Column("image_url", sa.String(2048), nullable=True),
        sa.Column("designation", sa.String(255), nullable=True),
        sa.Column("ratio", sa.String(255), nullable=True),
        sa.Column("printing", sa.String(255), nullable=True),
        sa.Column("price", sa.String(255), nullable=True),
        sa.Column("barcode", sa.String(255), nullable=True),
        sa.Column("sku", sa.String(255), nullable=True),
        sa.Column("publication_date", sa.String(255), nullable=True),
        sa.Column("artist", sa.String(255), nullable=True),
        sa.Column("retailer", sa.String(255), nullable=True),
        sa.UniqueConstraint("identity_id", "source", "listing_key", name="uq_issue_cover_listing"),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    if db.scalar(sa.text("SELECT 1 FROM issue_cover_listings LIMIT 1")):
        raise RuntimeError("Downgrade would lose cover listings. Restore the backup.")
    for table, columns in _ADDITIONS.items():
        target = sa.table(table, *(sa.column(name) for name in columns))
        if db.scalar(
            sa.select(1)
            .select_from(target)
            .where(sa.or_(*(column.is_not(None) for column in target.c)))
            .limit(1)
        ):
            raise RuntimeError("Downgrade would lose indexed metadata. Restore the backup.")
    op.drop_table("issue_cover_listings")
    for table, columns in _ADDITIONS.items():
        for name in columns:
            op.drop_column(table, name)

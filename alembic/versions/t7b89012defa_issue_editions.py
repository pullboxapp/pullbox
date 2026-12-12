"""Project accepted issue edition facts without opening comics or claiming a printing."""

import json

import sqlalchemy as sa

from alembic import op
from pullbox.core.issue_barcodes import barcode_gtin, upc_supplement

revision = "t7b89012defa"
down_revision = "s6a78901cdef"
branch_labels = None
depends_on = None


def _columns():
    return (
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def _parent():
    return sa.Column(
        "issue_edition_id",
        sa.Integer,
        sa.ForeignKey("issue_editions.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "sqlite":
        db.execute(sa.text("UPDATE issues SET id=id WHERE 1=0"))
    editions = op.create_table(
        "issue_editions",
        *_columns(),
        sa.Column(
            "issue_id", sa.Integer, sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("edition_key", sa.String(128), nullable=False),
        sa.UniqueConstraint("issue_id", "edition_key", name="uq_issue_edition_key"),
    )
    codes = op.create_table(
        "issue_edition_identifiers",
        *_columns(),
        _parent(),
        sa.Column("scheme", sa.String(8), nullable=False),
        sa.Column("literal", sa.String(40), nullable=False),
        sa.Column("normalized", sa.String(14), nullable=False),
        sa.Column("supplement", sa.String(5)),
        sa.UniqueConstraint("issue_edition_id", "scheme", name="uq_issue_edition_identifier"),
        sa.CheckConstraint("scheme IN ('isbn','upc','gtin')", name="ck_edition_identifier_scheme"),
        sa.CheckConstraint(
            "supplement IS NULL OR (scheme='upc' AND length(supplement) IN (2,5))",
            name="ck_edition_supplement",
        ),
    )
    op.create_index(
        "ix_issue_edition_identifier_lookup", "issue_edition_identifiers", ["scheme", "normalized"]
    )
    prices = op.create_table(
        "issue_edition_prices",
        *_columns(),
        _parent(),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("country", sa.String(2)),
        sa.Column("currency", sa.String(3)),
        sa.Column("amount", sa.Text(), nullable=False),
        sa.UniqueConstraint("issue_edition_id", "position", name="uq_issue_edition_price_position"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_edition_price_position"),
        sa.CheckConstraint(
            "country IS NOT NULL OR currency IS NOT NULL", name="ck_edition_price_context"
        ),
    )
    after = 0
    while batch := db.execute(
        sa.text(
            """SELECT id, issue_id, snapshot_json FROM issue_metadata_baselines
        WHERE id > :after AND (snapshot_json LIKE '%"isbn"%' OR snapshot_json LIKE '%"upc"%'
        OR snapshot_json LIKE '%"gtin"%' OR snapshot_json LIKE '%"prices"%') ORDER BY id LIMIT 32"""
        ),
        {"after": after},
    ).all():
        after = batch[-1][0]
        for _, issue_id, payload in batch:
            snapshot = json.loads(payload)
            if snapshot.get("entity_kind") != "issue" or snapshot.get("schema_version", 1) != 1:
                raise RuntimeError(f"Review the metadata baseline for issue {issue_id}")
            accepted = {
                o["field"]
                for o in snapshot.get("origins", [])
                if o.get("user_override") is True
                or o.get("provider_managed") is True
                or o.get("copied_from")
                or o.get("source")
            }
            selected = {
                k: v
                for k, v in snapshot["values"].items()
                if k in accepted and k in ("isbn", "upc", "gtin", "prices") and v
            }
            if not selected:
                continue
            owner = db.execute(
                editions.insert().values(issue_id=issue_id, edition_key="library")
            ).inserted_primary_key[0]
            for position, price in enumerate(selected.pop("prices", ())):
                db.execute(
                    prices.insert().values(
                        issue_edition_id=owner,
                        position=position,
                        country=price.get("country"),
                        currency=price.get("currency"),
                        amount=price["amount"],
                    )
                )
            for scheme, literal in selected.items():
                normalized = barcode_gtin(scheme, literal)
                if not normalized:
                    raise RuntimeError(f"Review the {scheme} for issue {issue_id}")
                db.execute(
                    codes.insert().values(
                        issue_edition_id=owner,
                        scheme=scheme,
                        literal=literal,
                        normalized=normalized,
                        supplement=upc_supplement(literal) if scheme == "upc" else None,
                    )
                )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM issue_editions LIMIT 1")).first():
        raise RuntimeError(
            "Downgrade would discard edition records. Restore the pre-upgrade backup."
        )
    op.drop_table("issue_edition_prices")
    op.drop_table("issue_edition_identifiers")
    op.drop_table("issue_editions")

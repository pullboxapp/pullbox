"""Accepted edition facts. The library selection does not identify an owned printing."""

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class IssueCoverListing(Base, IdentityMixin, TimestampMixin):
    """A source's listing for an issue, not a library edition or an owned copy."""

    __tablename__ = "issue_cover_listings"
    __table_args__ = (
        UniqueConstraint("identity_id", "source", "listing_key", name="uq_issue_cover_listing"),
    )

    identity_id: Mapped[int] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(50))
    listing_key: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(1024))
    external_id: Mapped[str | None] = mapped_column(String(255))
    original_group: Mapped[str | None] = mapped_column(String(255))
    resource_url: Mapped[str | None] = mapped_column(String(2048))
    image_url: Mapped[str | None] = mapped_column(String(2048))
    designation: Mapped[str | None] = mapped_column(String(255))
    ratio: Mapped[str | None] = mapped_column(String(255))
    printing: Mapped[str | None] = mapped_column(String(255))
    price: Mapped[str | None] = mapped_column(String(255))
    barcode: Mapped[str | None] = mapped_column(String(255))
    isbn: Mapped[str | None] = mapped_column(String(255))
    sku: Mapped[str | None] = mapped_column(String(255))
    publication_date: Mapped[str | None] = mapped_column(String(255))
    artist: Mapped[str | None] = mapped_column(String(255))
    retailer: Mapped[str | None] = mapped_column(String(255))


class IssueEdition(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "issue_editions"
    __table_args__ = (UniqueConstraint("issue_id", "edition_key", name="uq_issue_edition_key"),)

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    edition_key: Mapped[str] = mapped_column(String(128))
    variant_name: Mapped[str | None] = mapped_column(String(255))
    cover_type: Mapped[str | None] = mapped_column(String(255))
    printing: Mapped[str | None] = mapped_column(String(255))
    edition_format: Mapped[str | None] = mapped_column(String(255))


class IssueEditionIdentifier(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "issue_edition_identifiers"
    __table_args__ = (
        UniqueConstraint("issue_edition_id", "scheme", name="uq_issue_edition_identifier"),
        Index("ix_issue_edition_identifier_lookup", "scheme", "normalized"),
        CheckConstraint(
            "scheme IN ('isbn','upc','gtin','sku')", name="ck_edition_identifier_scheme"
        ),
        CheckConstraint(
            "supplement IS NULL OR (scheme='upc' AND length(supplement) IN (2,5))",
            name="ck_edition_supplement",
        ),
    )

    issue_edition_id: Mapped[int] = mapped_column(
        ForeignKey("issue_editions.id", ondelete="CASCADE")
    )
    scheme: Mapped[str] = mapped_column(String(8))
    literal: Mapped[str] = mapped_column(String(40))
    normalized: Mapped[str] = mapped_column(String(40))
    supplement: Mapped[str | None] = mapped_column(String(5))


class IssueEditionPrice(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "issue_edition_prices"
    __table_args__ = (
        UniqueConstraint("issue_edition_id", "position", name="uq_issue_edition_price_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_edition_price_position"),
        CheckConstraint(
            "country IS NOT NULL OR currency IS NOT NULL", name="ck_edition_price_context"
        ),
    )

    issue_edition_id: Mapped[int] = mapped_column(
        ForeignKey("issue_editions.id", ondelete="CASCADE")
    )
    position: Mapped[int]
    country: Mapped[str | None] = mapped_column(String(2))
    currency: Mapped[str | None] = mapped_column(String(3))
    # Keep decimal scale, leading zeros and decimal precision on SQLite as well as PostgreSQL.
    amount: Mapped[str] = mapped_column(Text)

"""Library issue cover catalog, independent of the edition or files owned."""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, UniqueConstraint, event, insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime
from pullbox.models.issue import Issue


def primary_cover(issue_id: int) -> dict[str, object]:
    return {
        "issue_id": issue_id,
        "variant_key": "primary",
        "name": "Cover A",
        "designation": "A",
        "category": "primary",
        "is_reprint": False,
    }


class IssueVariant(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "issue_variants"
    __table_args__ = (
        UniqueConstraint("issue_id", "variant_key", name="uq_issue_variant_key"),
        CheckConstraint("printing IS NULL OR printing > 0", name="ck_issue_variant_printing"),
        CheckConstraint(
            "variant_key <> 'primary' OR (NOT is_reprint AND category = 'primary')",
            name="ck_issue_variant_primary",
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    variant_key: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(1024))
    category: Mapped[str] = mapped_column(String(32))
    designation: Mapped[str | None] = mapped_column(String(255))
    is_reprint: Mapped[bool]
    printing: Mapped[int | None]
    ratio: Mapped[str | None] = mapped_column(String(255))
    finish: Mapped[str | None] = mapped_column(String(64))
    treatment: Mapped[str | None] = mapped_column(String(128))


class IssueCoverRecovery(Base, IdentityMixin, TimestampMixin):
    """One-use evidence of a manual selection, never proof of ownership."""

    __tablename__ = "issue_cover_recoveries"
    __table_args__ = (
        UniqueConstraint("issue_id", name="uq_cover_recovery_issue"),
        Index("ix_cover_recovery_variant", "variant_id"),
        CheckConstraint(
            "length(file_hash) = 64 AND length(evidence) = 64", name="ck_cover_recovery_proof"
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    variant_id: Mapped[int] = mapped_column(ForeignKey("issue_variants.id", ondelete="CASCADE"))
    file_hash: Mapped[str] = mapped_column(String(64))
    evidence: Mapped[str] = mapped_column(String(64))


class LibraryFileVariant(Base, IdentityMixin, TimestampMixin):
    """One operator decision per digital file, never a claim about a print copy.

    No decision means unidentified. A missing variant with evidence needs review.
    """

    __tablename__ = "library_file_variants"
    __table_args__ = (
        UniqueConstraint("library_file_id", name="uq_file_variant_file"),
        Index("ix_file_variant_variant", "variant_id"),
        CheckConstraint(
            "variant_id IS NULL OR evidence IS NOT NULL", name="ck_file_variant_evidence"
        ),
    )

    library_file_id: Mapped[int] = mapped_column(ForeignKey("library_files.id", ondelete="CASCADE"))
    variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_variants.id", ondelete="SET NULL")
    )
    placement: Mapped[str] = mapped_column(String(64))
    evidence: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[str] = mapped_column(String(32))


class IssueVariantSource(Base, IdentityMixin, TimestampMixin):
    """Base issue identities support Cover A; listings already carry their parent ID."""

    __tablename__ = "issue_variant_sources"
    __table_args__ = (
        Index("ix_issue_variant_sources_variant", "variant_id"),
        UniqueConstraint("identity_id", name="uq_issue_variant_base"),
        UniqueConstraint("listing_id", name="uq_issue_variant_listing"),
        CheckConstraint(
            "(identity_id IS NULL) <> (listing_id IS NULL)", name="ck_issue_variant_evidence"
        ),
    )

    variant_id: Mapped[int] = mapped_column(ForeignKey("issue_variants.id", ondelete="CASCADE"))
    identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_cover_listings.id", ondelete="CASCADE")
    )
    indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class IssueVariantIdentifier(Base, IdentityMixin, TimestampMixin):
    """An observed printed code, never a claim about the file in the library."""

    __tablename__ = "issue_variant_identifiers"
    __table_args__ = (
        UniqueConstraint("source_id", "source", "scheme", name="uq_variant_code"),
        Index("ix_variant_code_lookup", "scheme", "normalized", "supplement"),
        CheckConstraint("scheme IN ('isbn','upc','gtin','sku')", name="ck_variant_code"),
        CheckConstraint(
            "supplement IS NULL OR (scheme = 'upc' AND length(supplement) IN (2,5))",
            name="ck_variant_supplement",
        ),
    )

    source_id: Mapped[int] = mapped_column(
        ForeignKey("issue_variant_sources.id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(50))
    scheme: Mapped[str] = mapped_column(String(8))
    literal: Mapped[str] = mapped_column(String(255))
    normalized: Mapped[str] = mapped_column(String(255))
    supplement: Mapped[str | None] = mapped_column(String(5))


class IssueVariantCredit(Base, IdentityMixin, TimestampMixin):
    """Front-cover work only. Does not contribute to interior or file billing."""

    __tablename__ = "issue_variant_credits"
    __table_args__ = (
        UniqueConstraint("source_id", "source", "credit_key", name="uq_variant_credit"),
        Index("ix_variant_credit_profile", "profile_id"),
    )

    source_id: Mapped[int] = mapped_column(
        ForeignKey("issue_variant_sources.id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(50))
    profile_id: Mapped[int] = mapped_column(ForeignKey("creator_profiles.id", ondelete="RESTRICT"))
    credit_key: Mapped[str] = mapped_column(String(64))
    content_external_id: Mapped[str | None] = mapped_column(String(255))
    credit_id: Mapped[str | None] = mapped_column(String(32))
    name_id: Mapped[str | None] = mapped_column(String(32))
    role_id: Mapped[str | None] = mapped_column(String(32))
    position: Mapped[int]
    credited_as: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(100))
    raw_role: Mapped[str] = mapped_column(String(100))


@event.listens_for(Session, "after_flush")
def _seed_primary_covers(session: Session, _context: object) -> None:
    # A provisional import may never attach a provider. Batch the new IDs in
    # the issue transaction, without issuing a second flush or claiming a file.
    rows = [primary_cover(issue.id) for issue in session.new if isinstance(issue, Issue)]
    if rows:
        session.connection().execute(insert(IssueVariant), rows)

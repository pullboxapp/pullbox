"""Provider evidence for physical and editorial classification, not file naming."""

from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class PublicationClassification(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "publication_classifications"
    __table_args__ = (
        CheckConstraint(
            "(series_identity_id IS NULL) <> (issue_identity_id IS NULL)",
            name="ck_publication_owner",
        ),
        CheckConstraint(
            "(volume_designation IS NULL AND volume_number IS NULL) OR "
            "(volume_designation IS NOT NULL AND volume_number IS NOT NULL AND volume_number > 0)",
            name="ck_publication_ordinal",
        ),
        UniqueConstraint("series_identity_id", "source", name="uq_publication_series"),
        UniqueConstraint("issue_identity_id", "source", name="uq_publication_issue"),
    )
    series_identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("series_external_identities.id", ondelete="CASCADE")
    )
    issue_identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(255))
    identity_revision: Mapped[int]
    publication_type: Mapped[str | None] = mapped_column(String(32))
    publishing_format: Mapped[str | None] = mapped_column(String(32))
    issue_designation: Mapped[str | None] = mapped_column(String(32))
    edition_types: Mapped[list[str]] = mapped_column(JSON)
    binding: Mapped[str | None] = mapped_column(String(32))
    construction: Mapped[str | None] = mapped_column(String(32))
    volume_designation: Mapped[str | None] = mapped_column(String(16))
    volume_number: Mapped[int | None]
    raw_labels: Mapped[dict[str, str]] = mapped_column(JSON)

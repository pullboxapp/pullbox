"""A catalog reference belongs to one confirmed edition, not the entire run."""

from datetime import datetime

from sqlalchemy import JSON, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime


class LocgEditionParent(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "locg_edition_parents"
    __table_args__ = (
        UniqueConstraint("issue_identity_id", name="uq_locg_edition_owner"),
        Index("ix_locg_edition_parent", "parent_external_id"),
    )

    issue_identity_id: Mapped[int] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    confirmation_id: Mapped[int] = mapped_column(
        ForeignKey("issue_identity_events.id", ondelete="CASCADE")
    )
    identity_revision: Mapped[int]
    external_id: Mapped[str] = mapped_column(String(255))
    parent_external_id: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str | None] = mapped_column(String(200))
    overview: Mapped[dict[str, str] | None] = mapped_column(JSON(none_as_null=True))
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

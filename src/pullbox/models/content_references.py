"""Descriptive links only. The referenced publication need not be in the library."""

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class ContentArcReference(Base, IdentityMixin, TimestampMixin):
    """Provider arc identity scoped by the indexed story, not a tracked arc."""

    __tablename__ = "content_arc_references"
    __table_args__ = (
        UniqueConstraint("content_id", "arc_external_id", name="uq_content_arc_reference"),
        CheckConstraint("length(name) BETWEEN 1 AND 255", name="ck_content_arc_name"),
    )

    content_id: Mapped[int] = mapped_column(ForeignKey("issue_contents.id", ondelete="CASCADE"))
    arc_external_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    disambiguation: Mapped[str | None] = mapped_column(String(255))


class ContentReprint(Base, IdentityMixin, TimestampMixin):
    """Origin or destination of this story. Only the other issue is mandatory."""

    __tablename__ = "content_reprints"
    __table_args__ = (
        UniqueConstraint("content_id", "external_id", name="uq_content_reprint_external"),
        CheckConstraint(
            "direction IN ('origin','destination')", name="ck_content_reprint_direction"
        ),
    )

    content_id: Mapped[int] = mapped_column(ForeignKey("issue_contents.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(String(255))
    direction: Mapped[str] = mapped_column(String(16))
    related_issue_external_id: Mapped[str] = mapped_column(String(255))
    related_story_external_id: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)

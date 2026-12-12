"""Publisher ORM model."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pullbox.models.base import Base, IdentityMixin, TimestampMixin

if TYPE_CHECKING:
    from pullbox.models.series import Series


class Imprint(Base, IdentityMixin, TimestampMixin):
    """The same label under a different publisher is a different imprint."""

    __tablename__ = "imprints"
    __table_args__ = (UniqueConstraint("publisher_id", "name", name="uq_imprint_publisher_name"),)

    publisher_id: Mapped[int] = mapped_column(ForeignKey("publishers.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))


class Publisher(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "publishers"

    comicvine_id: Mapped[int | None] = mapped_column(unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text)
    logo_path: Mapped[str | None] = mapped_column(String(500))
    comicvine_url: Mapped[str | None] = mapped_column(String(500))

    # Relationships
    series: Mapped[list[Series]] = relationship(back_populates="publisher")

"""Library-wide profiles. Incarnations never share identity just because names match."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime


class LibraryCharacter(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "library_characters"
    __table_args__ = (
        UniqueConstraint("source", "external_id", "universe_id", name="uq_library_character_scope"),
        CheckConstraint("source IN ('locg','metron_api')", name="ck_library_character_source"),
        {"sqlite_autoincrement": True},
    )
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(255))
    # Empty means the provider did not attribute a universe, never a wildcard.
    universe_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    alternate_name: Mapped[str | None] = mapped_column(String(255))
    resource_url: Mapped[str | None] = mapped_column(String(2048))
    image_url: Mapped[str | None] = mapped_column(String(2048))
    description: Mapped[str | None] = mapped_column(Text)
    aliases: Mapped[list[str] | None] = mapped_column(JSON)
    relationships: Mapped[dict[str, object] | None] = mapped_column(JSON)
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class CharacterOccurrence(Base, IdentityMixin, TimestampMixin):
    """Issue-level Metron observation or a specific LOCG cast member with its own role."""

    __tablename__ = "character_occurrences"
    __table_args__ = (
        UniqueConstraint("identity_id", "occurrence_key", name="uq_character_occurrence"),
    )
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    parent_id: Mapped[int] = mapped_column(
        ForeignKey("series_external_identities.id", ondelete="CASCADE"), index=True
    )
    character_id: Mapped[int] = mapped_column(
        ForeignKey("library_characters.id", ondelete="CASCADE"), index=True
    )
    appearance_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_appearances.id", ondelete="CASCADE"), index=True
    )
    occurrence_key: Mapped[str] = mapped_column(String(255))

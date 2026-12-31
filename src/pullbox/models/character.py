"""Library-wide profiles. Incarnations never share identity just because names match."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime
from pullbox.models.registry_owner import RegistryOwner, owner_check


class LibraryCharacter(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "library_characters"
    __table_args__ = (
        UniqueConstraint("source", "external_id", "universe_id", name="uq_library_character_scope"),
        CheckConstraint(
            "source IN ('locg','metron_api','comicvine_api','gcd_local')",
            name="ck_library_character_source",
        ),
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


class IssueCharacterDecision(Base, IdentityMixin, TimestampMixin):
    """The occurrence is provider evidence. This choice belongs to the saved name."""

    __tablename__ = "issue_character_decisions"
    __table_args__ = (
        UniqueConstraint("appearance_id", name="uq_issue_character_decision"),
        CheckConstraint(
            "decision IN ('confirmed','local','undone')", name="ck_issue_character_decision"
        ),
    )
    appearance_id: Mapped[int] = mapped_column(
        ForeignKey("issue_appearances.id", ondelete="CASCADE")
    )
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_characters.id", ondelete="SET NULL"), index=True
    )
    decision: Mapped[str] = mapped_column(String(12))
    evidence_key: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int]


class CharacterMatch(Base, IdentityMixin, TimestampMixin):
    """Operator decisions are independent of provider claims and original credits."""

    __tablename__ = "character_matches"
    __table_args__ = (
        CheckConstraint("locg_id <> target_id", name="ck_character_match_distinct"),
        CheckConstraint(
            "decision IN ('confirmed','rejected','undone')",
            name="ck_character_match_decision",
        ),
        UniqueConstraint("locg_id", "target_id", name="uq_character_match_pair"),
        CheckConstraint(
            "target_source IN ('comicvine_api','gcd_local','metron_api')",
            name="ck_character_match_source",
        ),
        Index(
            "uq_character_match_provider",
            "locg_id",
            "target_source",
            unique=True,
            sqlite_where=text("decision = 'confirmed'"),
            postgresql_where=text("decision = 'confirmed'"),
        ),
        Index(
            "uq_character_match_target_id",
            "target_id",
            unique=True,
            sqlite_where=text("decision = 'confirmed'"),
            postgresql_where=text("decision = 'confirmed'"),
        ),
    )
    locg_id: Mapped[int] = mapped_column(ForeignKey("library_characters.id", ondelete="CASCADE"))
    target_id: Mapped[int] = mapped_column(ForeignKey("library_characters.id", ondelete="CASCADE"))
    target_source: Mapped[str] = mapped_column(String(50))
    scope_key: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(12))
    revision: Mapped[int] = mapped_column()


class CharacterOccurrence(Base, IdentityMixin, TimestampMixin, RegistryOwner):
    """An issue-level credit or a specific story appearance with its own role."""

    __tablename__ = "character_occurrences"
    __table_args__ = (
        owner_check("ck_character_registry_owner"),
        UniqueConstraint("identity_id", "occurrence_key", name="uq_character_occurrence"),
    )
    character_id: Mapped[int] = mapped_column(
        ForeignKey("library_characters.id", ondelete="CASCADE"), index=True
    )
    appearance_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_appearances.id", ondelete="CASCADE"), index=True
    )
    occurrence_key: Mapped[str] = mapped_column(String(255))


class CharacterRelation(Base, IdentityMixin, TimestampMixin):
    """A provider edge, not an assertion that its target shares this incarnation."""

    __tablename__ = "character_relations"
    __table_args__ = (
        UniqueConstraint("character_id", "relation_id", name="uq_character_relation"),
    )
    character_id: Mapped[int] = mapped_column(
        ForeignKey("library_characters.id", ondelete="CASCADE")
    )
    relation_id: Mapped[str] = mapped_column(String(255))
    type_id: Mapped[str] = mapped_column(String(255))
    reverse: Mapped[bool]
    kind: Mapped[str] = mapped_column(String(255))
    external_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    disambiguation: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)


class CharacterTeam(Base, IdentityMixin, TimestampMixin):
    """Team explicitly credited for this appearance, not the entire cast."""

    __tablename__ = "character_teams"
    __table_args__ = (UniqueConstraint("appearance_id", "external_id", name="uq_character_team"),)
    appearance_id: Mapped[int] = mapped_column(
        ForeignKey("content_appearances.id", ondelete="CASCADE")
    )
    external_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    universe_id: Mapped[str | None] = mapped_column(String(255))

"""Separate subject identities from the exact labels on accepted and evidence rows."""

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class LibrarySubject(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "library_subjects"
    __table_args__ = (
        CheckConstraint("kind IN ('teams','locations','universes')", name="ck_subject_kind"),
        CheckConstraint("length(trim(name)) > 0", name="ck_subject_name"),
        CheckConstraint(
            "(source IS NULL AND external_id IS NULL) OR "
            "(source IS NOT NULL AND external_id IS NOT NULL AND length(external_id) > 0)",
            name="ck_subject_provider",
        ),
        UniqueConstraint(
            "kind", "source", "external_id", "universe_id", name="uq_subject_identity"
        ),
    )
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(4096))
    source: Mapped[str | None] = mapped_column(String(32))
    external_id: Mapped[str | None] = mapped_column(String(255))
    universe_id: Mapped[str] = mapped_column(String(255), default="", server_default="")
    designation: Mapped[str | None] = mapped_column(String(4096))
    disambiguation: Mapped[str | None] = mapped_column(String(255))


class SubjectMembership(Base, IdentityMixin, TimestampMixin):
    """One owner per edge. Deleting an edge never deletes the shared subject."""

    __tablename__ = "subject_memberships"
    __table_args__ = (
        CheckConstraint(
            "CASE WHEN appearance_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN universe_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN content_appearance_id IS NULL THEN 0 ELSE 1 END + "
            "CASE WHEN character_team_id IS NULL THEN 0 ELSE 1 END = 1",
            name="ck_subject_owner",
        ),
        UniqueConstraint("appearance_id", name="uq_subject_appearance"),
        UniqueConstraint("universe_id", name="uq_subject_universe"),
        UniqueConstraint("content_appearance_id", name="uq_subject_content"),
        UniqueConstraint("character_team_id", name="uq_subject_character_team"),
    )
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("library_subjects.id", ondelete="RESTRICT"), index=True
    )
    appearance_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_appearances.id", ondelete="CASCADE")
    )
    universe_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_universes.id", ondelete="CASCADE")
    )
    content_appearance_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_appearances.id", ondelete="CASCADE")
    )
    character_team_id: Mapped[int | None] = mapped_column(
        ForeignKey("character_teams.id", ondelete="CASCADE")
    )

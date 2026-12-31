"""Creator ORM model and IssueCreator junction table."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - SQLAlchemy resolves mapped types at runtime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime
from pullbox.models.registry_owner import RegistryOwner, owner_check

if TYPE_CHECKING:
    from pullbox.models.issue import Issue


class Creator(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "creators"

    comicvine_id: Mapped[int | None] = mapped_column(unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    comicvine_url: Mapped[str | None] = mapped_column(String(500))

    # Relationships
    issues: Mapped[list[Issue]] = relationship(
        secondary="issue_creators", back_populates="creators"
    )


class IssueCreator(Base):
    """Junction table: Issue <-> Creator with role."""

    __tablename__ = "issue_creators"

    issue_id: Mapped[int] = mapped_column(
        ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True
    )
    creator_id: Mapped[int] = mapped_column(
        ForeignKey("creators.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(100))


class IssueCreatorDecision(Base, IdentityMixin, TimestampMixin):
    """Manual navigation choice for one byline. Lost evidence must not redirect it."""

    __tablename__ = "issue_creator_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["issue_id", "creator_id"],
            ["issue_creators.issue_id", "issue_creators.creator_id"],
            ondelete="CASCADE",
            name="fk_issue_creator_decision_credit",
        ),
        UniqueConstraint("issue_id", "creator_id", name="uq_issue_creator_decision"),
        CheckConstraint(
            "decision IN ('confirmed','local','undone')", name="ck_issue_creator_decision"
        ),
    )

    issue_id: Mapped[int]
    creator_id: Mapped[int]
    profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("creator_profiles.id", ondelete="SET NULL"), index=True
    )
    decision: Mapped[str] = mapped_column(String(12))
    credit_key: Mapped[str] = mapped_column(String(64))
    evidence_key: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int]


class CreatorProfile(Base, IdentityMixin, TimestampMixin):
    """Only an explicit external person ID identifies a profile, never the name."""

    __tablename__ = "creator_profiles"
    __table_args__ = (
        UniqueConstraint("namespace", "external_id", name="uq_creator_profile_identity"),
        CheckConstraint(
            "namespace IN ('comicvine','metron','locg','gcd')", name="ck_creator_profile_namespace"
        ),
    )
    namespace: Mapped[str] = mapped_column(String(24))
    external_id: Mapped[str] = mapped_column(String(32))
    creator_id: Mapped[int | None] = mapped_column(
        ForeignKey("creators.id", ondelete="SET NULL"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    aliases: Mapped[list[str] | None] = mapped_column(JSON)
    biography: Mapped[str | None] = mapped_column(Text)
    resource_url: Mapped[str | None] = mapped_column(String(2048))
    image_url: Mapped[str | None] = mapped_column(String(2048))
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # External person IDs asserted by Metron, not links to a selected library credit.
    metron_cv_id: Mapped[str | None] = mapped_column(String(32), index=True)
    metron_gcd_id: Mapped[str | None] = mapped_column(String(32), index=True)


class CreatorCredit(Base, IdentityMixin, TimestampMixin, RegistryOwner):
    """A provider observation, not a replacement for the selected IssueCreator."""

    __tablename__ = "creator_credits"
    __table_args__ = (
        owner_check("ck_creator_registry_owner"),
        UniqueConstraint(
            "identity_id", "source", "credit_key", name="uq_creator_credit_observation"
        ),
        CheckConstraint(
            "scope IN ('issue','story','cover','preview','supplement','production')",
            name="ck_creator_credit_scope",
        ),
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("creator_profiles.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(32))
    credit_key: Mapped[str] = mapped_column(String(64))
    position: Mapped[int]
    scope: Mapped[str] = mapped_column(String(16))
    content_external_id: Mapped[str | None] = mapped_column(String(255))
    credit_id: Mapped[str | None] = mapped_column(String(32))
    name_id: Mapped[str | None] = mapped_column(String(32))
    role_id: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(100))
    raw_role: Mapped[str] = mapped_column(String(100))
    credited_as: Mapped[str] = mapped_column(String(255))
    cover_upc: Mapped[str | None] = mapped_column(String(17))


class CreatorMatch(Base, IdentityMixin, TimestampMixin):
    """Only operator decisions are persisted. Automatic associations are derived."""

    __tablename__ = "creator_matches"
    __table_args__ = (
        UniqueConstraint("anchor_id", "target_id", name="uq_creator_match_pair"),
        CheckConstraint("anchor_id <> target_id", name="ck_creator_match_distinct"),
        CheckConstraint(
            "decision IN ('confirmed','rejected','undone')", name="ck_creator_match_decision"
        ),
    )

    anchor_id: Mapped[int] = mapped_column(ForeignKey("creator_profiles.id", ondelete="CASCADE"))
    target_id: Mapped[int] = mapped_column(
        ForeignKey("creator_profiles.id", ondelete="CASCADE"), index=True
    )
    scope_key: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(12))
    revision: Mapped[int] = mapped_column()

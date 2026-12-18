"""Story-level metadata stays separate from issue credits and labels."""

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pullbox.models.base import Base, IdentityMixin, TimestampMixin


class ContentAppearance(Base, IdentityMixin, TimestampMixin):
    """A provider occurrence, not a unique cast member or a reading-order entry."""

    __tablename__ = "content_appearances"
    __table_args__ = (
        UniqueConstraint("content_id", "kind", "position", name="uq_content_appearance_position"),
        UniqueConstraint(
            "content_id", "kind", "external_id", name="uq_content_appearance_external"
        ),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_appearance_position"),
        CheckConstraint(
            "kind IN ('characters','teams','locations','universes')",
            name="ck_content_appearance_kind",
        ),
        CheckConstraint("length(name) BETWEEN 1 AND 255", name="ck_content_appearance_name"),
    )

    content_id: Mapped[int] = mapped_column(ForeignKey("issue_contents.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    external_id: Mapped[str] = mapped_column(String(255))
    resource_external_id: Mapped[str] = mapped_column(String(255))
    alternate_name: Mapped[str | None] = mapped_column(String(255))
    resource_url: Mapped[str | None] = mapped_column(String(2048))
    image_url: Mapped[str | None] = mapped_column(String(2048))
    name: Mapped[str] = mapped_column(String(255))
    name_external_id: Mapped[str | None] = mapped_column(String(255))
    disambiguation: Mapped[str | None] = mapped_column(String(255))
    designation: Mapped[str | None] = mapped_column(String(255))
    universe_external_id: Mapped[str | None] = mapped_column(String(255))
    role_external_id: Mapped[str | None] = mapped_column(String(255))
    role: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    is_flashback: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_ca_is_flashback")
    )
    is_origin: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_ca_is_origin")
    )
    is_death: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_ca_is_death")
    )


class ContentCredit(Base, IdentityMixin, TimestampMixin):
    """Provider attribution or literal evidence for a single indexed occurrence."""

    __tablename__ = "content_credits"
    __table_args__ = (
        UniqueConstraint("content_id", "position", name="uq_content_credit_position"),
        UniqueConstraint("content_id", "external_id", name="uq_content_credit_external"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_credit_position"),
        CheckConstraint("length(role) BETWEEN 1 AND 100", name="ck_content_credit_role"),
        CheckConstraint(
            "(external_id IS NOT NULL AND creator_external_id IS NOT NULL "
            "AND name_external_id IS NOT NULL AND role_external_id IS NOT NULL "
            "AND creator_name IS NOT NULL AND literal_text IS NULL) OR "
            "(external_id IS NULL AND creator_external_id IS NULL AND name_external_id IS NULL "
            "AND role_external_id IS NULL AND creator_name IS NULL AND literal_text IS NOT NULL)",
            name="ck_content_credit_evidence",
        ),
    )

    content_id: Mapped[int] = mapped_column(ForeignKey("issue_contents.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(100))
    external_id: Mapped[str | None] = mapped_column(String(255))
    role_external_id: Mapped[str | None] = mapped_column(String(255))
    creator_external_id: Mapped[str | None] = mapped_column(String(255))
    name_external_id: Mapped[str | None] = mapped_column(String(255))
    creator_name: Mapped[str | None] = mapped_column(String(255))
    credit_name: Mapped[str | None] = mapped_column(String(255))
    literal_text: Mapped[str | None] = mapped_column(Text)
    linked_person_id: Mapped[str | None] = mapped_column(String(255))
    credit_scope: Mapped[str | None] = mapped_column(String(24))
    credited_as: Mapped[str | None] = mapped_column(String(255))
    signed_as: Mapped[str | None] = mapped_column(String(255))
    signature_external_id: Mapped[str | None] = mapped_column(String(255))
    sourced_by: Mapped[str | None] = mapped_column(String(255))
    uncertain: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_cc_uncertain")
    )
    is_credited: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_cc_is_credited")
    )
    is_signed: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_cc_is_signed")
    )
    is_sourced: Mapped[bool | None] = mapped_column(
        Boolean(create_constraint=True, name="ck_cc_is_sourced")
    )


class ContentLabel(Base, IdentityMixin, TimestampMixin):
    """Ordered story genres and keywords. Only the literal spelling is shared."""

    __tablename__ = "content_labels"
    __table_args__ = (
        UniqueConstraint("content_id", "kind", "position", name="uq_content_label_position"),
        UniqueConstraint("content_id", "kind", "label_id", name="uq_content_label_name"),
        UniqueConstraint("content_id", "kind", "external_id", name="uq_content_label_external"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_label_position"),
        CheckConstraint(
            "(kind='genres' AND external_id IS NULL) OR "
            "(kind='keywords' AND external_id IS NOT NULL)",
            name="ck_content_label_kind",
        ),
    )

    content_id: Mapped[int] = mapped_column(ForeignKey("issue_contents.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    label_id: Mapped[int] = mapped_column(ForeignKey("issue_label_names.id", ondelete="RESTRICT"))
    external_id: Mapped[str | None] = mapped_column(String(255))

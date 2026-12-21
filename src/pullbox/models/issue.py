"""Issue ORM model and related enums."""

from __future__ import annotations

import enum
from datetime import date, datetime  # noqa: TC003 - SQLAlchemy needs this at runtime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy import (
    Enum as SQLAlchemyEnum,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from pullbox.core.catalog_page_count import CatalogPageCount
from pullbox.core.issue_numbers import (
    format_issue_number,
    issue_number_text_matches_numeric,
    normalize_issue_number_text,
)
from pullbox.core.issue_summary import SummaryType
from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime

if TYPE_CHECKING:
    from pullbox.models.creator import Creator
    from pullbox.models.library import LibraryFile
    from pullbox.models.series import Series
    from pullbox.models.story_arc import IssueStoryArc, StoryArc


class IssueType(enum.StrEnum):
    """Classification of comic format/type for naming templates."""

    ISSUE = "issue"
    ANNUAL = "annual"
    TPB = "tpb"
    OMNIBUS = "omnibus"
    GN = "gn"
    OGN = "ogn"
    HC = "hc"
    ONE_SHOT = "one_shot"
    SPECIAL = "special"
    DELUXE = "deluxe"
    COMPENDIUM = "compendium"
    VOLUME = "volume"

    @property
    def display_name(self) -> str:
        """Human-readable display name for use in naming templates."""
        return _ISSUE_TYPE_DISPLAY_NAMES[self]


_ISSUE_TYPE_DISPLAY_NAMES: dict[IssueType, str] = {
    IssueType.ISSUE: "",
    IssueType.ANNUAL: "Annual",
    IssueType.TPB: "TPB",
    IssueType.OMNIBUS: "Omnibus",
    IssueType.GN: "Graphic Novel",
    IssueType.OGN: "Original Graphic Novel",
    IssueType.HC: "Hardcover",
    IssueType.ONE_SHOT: "One Shot",
    IssueType.SPECIAL: "Special",
    IssueType.DELUXE: "Deluxe Edition",
    IssueType.COMPENDIUM: "Compendium",
    IssueType.VOLUME: "Volume",
}

_NON_STANDARD_ISSUE_TYPES: frozenset[IssueType] = frozenset(
    {
        IssueType.TPB,
        IssueType.OMNIBUS,
        IssueType.GN,
        IssueType.OGN,
        IssueType.HC,
        IssueType.ONE_SHOT,
        IssueType.SPECIAL,
        IssueType.DELUXE,
        IssueType.COMPENDIUM,
        IssueType.VOLUME,
    }
)


def is_non_standard_issue_type(issue_type: str | IssueType | None) -> bool:
    """Return True when an issue type should use the non-standard naming template."""
    if issue_type is None:
        return False
    if isinstance(issue_type, IssueType):
        return issue_type in _NON_STANDARD_ISSUE_TYPES
    try:
        return IssueType(issue_type) in _NON_STANDARD_ISSUE_TYPES
    except ValueError:
        return False


class IssueStatus(enum.StrEnum):
    UNKNOWN = "unknown"
    WANTED = "wanted"
    DOWNLOADING = "downloading"
    OWNED = "owned"
    SKIPPED = "skipped"


class IssueCoverBrand(Base, IdentityMixin, TimestampMixin):
    """An ordered label on this issue's cover, not a publisher or imprint."""

    __tablename__ = "issue_cover_brands"
    __table_args__ = (
        UniqueConstraint("issue_id", "position", name="uq_issue_cover_brand_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_cover_brand_position"),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    position: Mapped[int]
    name: Mapped[str] = mapped_column(String(255))


class IssueLabelName(Base, IdentityMixin, TimestampMixin):
    """Shared literal spelling, never a claim that two provider resources are identical."""

    __tablename__ = "issue_label_names"

    name: Mapped[str] = mapped_column(String(255), unique=True)


class IssueLabel(Base, IdentityMixin, TimestampMixin):
    """Independent ordered lists of tags, genres and library keywords on an issue."""

    __tablename__ = "issue_labels"
    __table_args__ = (
        UniqueConstraint("issue_id", "kind", "position", name="uq_issue_label_position"),
        UniqueConstraint("issue_id", "kind", "label_id", name="uq_issue_label_name"),
        CheckConstraint("kind IN ('tags', 'genres', 'keywords')", name="ck_issue_label_kind"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_label_position"),
        Index("ix_issue_labels_label_kind", "label_id", "kind"),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    label_id: Mapped[int] = mapped_column(ForeignKey("issue_label_names.id", ondelete="RESTRICT"))
    position: Mapped[int] = mapped_column(Integer)


class IssueAppearance(Base, IdentityMixin, TimestampMixin):
    """One accepted issue-level name, not a global identity inferred from spelling."""

    __tablename__ = "issue_appearances"
    __table_args__ = (
        UniqueConstraint("issue_id", "kind", "position", name="uq_issue_appearance_position"),
        UniqueConstraint("issue_id", "kind", "name", name="uq_issue_appearance_name"),
        CheckConstraint(
            "kind IN ('characters','teams','locations')", name="ck_issue_appearance_kind"
        ),
        CheckConstraint(
            "position BETWEEN 0 AND 127 OR (kind = 'characters' AND position BETWEEN 128 AND 511)",
            name="ck_issue_appearance_position",
        ),
        CheckConstraint(
            "(source IS NULL AND resource_id IS NULL) OR "
            "(source IS NOT NULL AND source IN ('comicvine_api','metron_api','gcd_local') "
            "AND resource_id IS NOT NULL AND length(resource_id) BETWEEN 1 AND 32)",
            name="ck_issue_appearance_resource",
        ),
        Index("ix_issue_appearances_kind_name", "kind", "name"),
        Index("ix_issue_appearances_resource", "source", "kind", "resource_id"),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    position: Mapped[int]
    name: Mapped[str] = mapped_column(String(255))
    source: Mapped[str | None] = mapped_column(String(32))
    resource_id: Mapped[str | None] = mapped_column(String(32))


class IssueRating(Base, IdentityMixin, TimestampMixin):
    """A community score, independent of the publisher's content classification."""

    __tablename__ = "issue_ratings"
    __table_args__ = (
        UniqueConstraint("issue_id", "source", name="uq_issue_rating_source"),
        CheckConstraint("length(source) BETWEEN 1 AND 32", name="ck_issue_rating_source"),
        CheckConstraint(
            "scale_max = 5 AND score_hundredths BETWEEN 0 AND 500",
            name="ck_issue_rating_score",
        ),
        CheckConstraint(
            "vote_count IS NULL OR (source = 'MetronInfo.xml' AND vote_count > 0)",
            name="ck_issue_rating_votes",
        ),
        Index(
            "uq_issue_rating_selected",
            "issue_id",
            unique=True,
            sqlite_where=text("selected = 1"),
            postgresql_where=text("selected"),
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32))
    score_hundredths: Mapped[int]
    scale_max: Mapped[int]
    vote_count: Mapped[int | None]
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    selected: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="ck_issue_rating_selected"), server_default=false()
    )


class IssueContent(Base, IdentityMixin, TimestampMixin):
    """One occurrence in a verified issue, not a new library issue or a reading-list chapter."""

    __tablename__ = "issue_contents"
    __table_args__ = (
        UniqueConstraint("issue_id", "source", "external_id", name="uq_issue_content_entry"),
        CheckConstraint("length(content_type) BETWEEN 1 AND 255", name="ck_content_type"),
        CheckConstraint(
            "page_count_thousandths IS NULL OR page_count_thousandths BETWEEN 0 AND 9999999999",
            name="ck_content_pages",
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(255))
    issue_external_id: Mapped[str] = mapped_column(String(255))
    series_external_id: Mapped[str] = mapped_column(String(255))
    sequence_number: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str] = mapped_column(String(255))
    content_kind: Mapped[str | None] = mapped_column(String(24))
    related_issue_external_id: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(255))
    title_inferred: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="ck_content_inferred")
    )
    feature: Mapped[str | None] = mapped_column(String(255))
    synopsis: Mapped[str | None] = mapped_column(Text)
    first_line: Mapped[str | None] = mapped_column(String(255))
    job_number: Mapped[str | None] = mapped_column(String(25))
    notes: Mapped[str | None] = mapped_column(Text)
    page_count_thousandths: Mapped[int | None] = mapped_column(BigInteger)
    page_count_uncertain: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="ck_content_uncertain")
    )
    cast_text: Mapped[str | None] = mapped_column(Text)
    reprint_notes: Mapped[str | None] = mapped_column(Text)


class IssueTitleEntry(Base, IdentityMixin, TimestampMixin):
    """Issue-level text, not an indexed story or a verified reprint relation."""

    __tablename__ = "issue_title_entries"
    __table_args__ = (
        UniqueConstraint("issue_id", "kind", "position", name="uq_issue_title_entry_position"),
        CheckConstraint("kind IN ('story_titles', 'reprints')", name="ck_issue_title_entry_kind"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_title_entry_position"),
        CheckConstraint("length(title) BETWEEN 1 AND 4096", name="ck_issue_title_entry_title"),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    position: Mapped[int]
    title: Mapped[str] = mapped_column(String(4096))


class IssueArcReference(Base, IdentityMixin, TimestampMixin):
    """An issue's descriptive arc tag, independent of tracked Story Arc membership."""

    __tablename__ = "issue_arc_references"
    __table_args__ = (
        UniqueConstraint("issue_id", "position", name="uq_issue_arc_ref_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_arc_ref_position"),
        CheckConstraint("length(name) BETWEEN 1 AND 500", name="ck_issue_arc_ref_name"),
        CheckConstraint(
            "arc_position IS NULL OR arc_position BETWEEN 1 AND 9999999999",
            name="ck_issue_arc_ref_chapter",
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    position: Mapped[int]
    name: Mapped[str] = mapped_column(String(500))
    arc_position: Mapped[int | None] = mapped_column(BigInteger)


class IssueReferenceLink(Base, IdentityMixin, TimestampMixin):
    """An ordered descriptive URL, independent of provider identity and acquisition."""

    __tablename__ = "issue_links"
    __table_args__ = (
        UniqueConstraint("issue_id", "position", name="uq_issue_link_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_link_position"),
        CheckConstraint("length(url) BETWEEN 1 AND 2048", name="ck_issue_link_url"),
        Index(
            "uq_issue_links_primary",
            "issue_id",
            unique=True,
            sqlite_where=text("is_primary = 1"),
            postgresql_where=text("is_primary"),
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    position: Mapped[int]
    url: Mapped[str] = mapped_column(String(2048))
    is_primary: Mapped[bool] = mapped_column(
        Boolean(create_constraint=True, name="ck_issue_link_primary"), server_default=false()
    )


class IssueUniverse(Base, IdentityMixin, TimestampMixin):
    """An ordered name and optional designation, not a globally unique universe."""

    __tablename__ = "issue_universes"
    __table_args__ = (
        UniqueConstraint("issue_id", "position", name="uq_issue_universe_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_universe_position"),
        CheckConstraint("length(name) BETWEEN 1 AND 4096", name="ck_issue_universe_name"),
        CheckConstraint(
            "designation IS NULL OR length(designation) BETWEEN 1 AND 4096",
            name="ck_issue_universe_designation",
        ),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    position: Mapped[int]
    name: Mapped[str] = mapped_column(String(4096))
    designation: Mapped[str | None] = mapped_column(String(4096))


class IssueSeriesGroup(Base, IdentityMixin, TimestampMixin):
    """An ordered ComicInfo label, not a series link or story arc membership."""

    __tablename__ = "issue_series_groups"
    __table_args__ = (
        UniqueConstraint("issue_id", "position", name="uq_issue_series_group_position"),
        CheckConstraint("position BETWEEN 0 AND 127", name="ck_issue_series_group_position"),
    )

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    position: Mapped[int]
    name: Mapped[str] = mapped_column(String(255))


class Issue(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "issues"
    __table_args__ = (
        Index(
            "uq_series_issue_number_text",
            "series_id",
            "issue_number_text",
            unique=True,
        ),
        Index(
            "ix_issues_series_number_order",
            "series_id",
            "issue_number",
            "issue_number_text",
            "id",
        ),
        Index("ix_issues_status", "status"),
        Index("ix_issues_release_date", "release_date"),
    )

    comicvine_id: Mapped[int | None] = mapped_column(unique=True, index=True)
    series_id: Mapped[int] = mapped_column(
        ForeignKey("series.id", ondelete="CASCADE"), nullable=False
    )
    issue_number: Mapped[float] = mapped_column(Float, nullable=False)
    issue_number_text: Mapped[str | None] = mapped_column(String(320), nullable=True)
    alternative_number: Mapped[str | None] = mapped_column(String(255))
    legacy_number: Mapped[str | None] = mapped_column(String(255))
    alternate_series: Mapped[str | None] = mapped_column(String(255))
    alternate_number: Mapped[str | None] = mapped_column(String(255))
    alternate_count: Mapped[int | None] = mapped_column(Integer)
    collection_title: Mapped[str | None] = mapped_column(String(4096))
    manga_volume: Mapped[str | None] = mapped_column(String(4096))
    black_and_white: Mapped[str | None] = mapped_column(String(7))
    manga: Mapped[str | None] = mapped_column(String(17))
    main_character_or_team: Mapped[str | None] = mapped_column(String(255))
    review: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    description_kind: Mapped[SummaryType | None] = mapped_column(
        SQLAlchemyEnum(
            SummaryType,
            native_enum=False,
            length=12,
            values_callable=lambda kinds: [kind.value for kind in kinds],
            create_constraint=True,
            name="ck_issues_description_kind",
        )
    )
    notes: Mapped[str | None] = mapped_column(Text)
    release_date: Mapped[date | None] = mapped_column(Date)
    cover_path: Mapped[str | None] = mapped_column(String(500))
    cover_url: Mapped[str | None] = mapped_column(String(500))
    comicvine_url: Mapped[str | None] = mapped_column(String(500))

    # Type classification
    issue_type: Mapped[IssueType] = mapped_column(
        SQLAlchemyEnum(IssueType, native_enum=False, length=20),
        default=IssueType.ISSUE,
        server_default=IssueType.ISSUE.name,
    )

    # Status tracking
    status: Mapped[IssueStatus] = mapped_column(
        SQLAlchemyEnum(IssueStatus), default=IssueStatus.SKIPPED
    )
    manual_skip: Mapped[bool] = mapped_column(default=False, server_default="0")

    # Metadata
    page_count: Mapped[int | None] = mapped_column(Integer)
    page_count_milli: Mapped[int | None] = mapped_column(Integer)
    page_count_uncertain: Mapped[bool | None]
    indicia_publisher: Mapped[str | None] = mapped_column(String(255))
    imprint_id: Mapped[int | None] = mapped_column(
        ForeignKey("imprints.id", ondelete="SET NULL"), index=True
    )
    publication_frequency: Mapped[str | None] = mapped_column(String(255))

    content_rating: Mapped[str | None] = mapped_column(String(128))
    age_classification: Mapped[str | None] = mapped_column(String(32))
    store_date: Mapped[date | None] = mapped_column(Date)
    foc_date: Mapped[date | None] = mapped_column(Date)
    publication_date: Mapped[str | None] = mapped_column(String(255))
    publication_date_iso: Mapped[str | None] = mapped_column(String(10))
    publication_date_precision: Mapped[str | None] = mapped_column(String(5))
    publication_date_uncertain: Mapped[bool | None]
    metadata_source: Mapped[str | None] = mapped_column(String(50))

    # Integrity check (added by utilities sprint UT-F.1)
    integrity_status: Mapped[str | None] = mapped_column(Text, default="unchecked")
    integrity_checked_at: Mapped[str | None] = mapped_column(Text)
    integrity_details: Mapped[str | None] = mapped_column(Text, default="{}")

    # Relationships
    series: Mapped[Series] = relationship(back_populates="issues")
    library_file: Mapped[LibraryFile | None] = relationship(
        back_populates="issue", uselist=False, foreign_keys="LibraryFile.issue_id"
    )
    creators: Mapped[list[Creator]] = relationship(
        secondary="issue_creators", back_populates="issues"
    )
    story_arcs: Mapped[list[StoryArc]] = relationship(
        secondary="issue_story_arcs", back_populates="issues", viewonly=True
    )
    story_arc_memberships: Mapped[list[IssueStoryArc]] = relationship(back_populates="issue")

    @validates("issue_number")
    def _dual_write_issue_number(self, _key: str, value: float) -> float:
        """Keep numeric-only callers compatible with exact-text storage."""
        previous_number = self.__dict__.get("issue_number")
        existing_text = self.__dict__.get("issue_number_text")
        if existing_text is not None and (
            previous_number is None or float(previous_number) == float(value)
        ):
            if not issue_number_text_matches_numeric(value, str(existing_text)):
                raise ValueError("issue number text must match the numeric issue number")
            return value

        self.__dict__["_dual_writing_issue_number_text"] = True
        try:
            self.issue_number_text = format_issue_number(value)
        finally:
            self.__dict__.pop("_dual_writing_issue_number_text", None)
        return value

    @validates("issue_number_text")
    def _normalize_issue_number_text(self, _key: str, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = normalize_issue_number_text(value)
        current_number = self.__dict__.get("issue_number")
        if (
            current_number is not None
            and not self.__dict__.get("_dual_writing_issue_number_text", False)
            and not issue_number_text_matches_numeric(float(current_number), normalized)
        ):
            raise ValueError("issue number text must match the numeric issue number")
        return normalized

    @property
    def catalog_pages(self) -> int | CatalogPageCount | None:
        if self.page_count_milli is None:
            return self.page_count
        return CatalogPageCount(
            milli=self.page_count_milli, uncertain=bool(self.page_count_uncertain)
        )

    @property
    def effective_issue_number_text(self) -> str:
        """Return exact text, deriving it for rows written by an older image."""
        return self.issue_number_text or format_issue_number(self.issue_number)

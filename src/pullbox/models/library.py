"""Library file and root ORM models."""

from __future__ import annotations

import enum
from datetime import datetime  # noqa: TC003 - SQLAlchemy needs this at runtime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy import (
    Enum as SQLAlchemyEnum,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from pullbox.models.base import Base, IdentityMixin, TimestampMixin, UTCDateTime

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from pullbox.models.issue import Issue
    from pullbox.models.series import Series


class FileFormat(enum.StrEnum):
    CBZ = "cbz"
    CBR = "cbr"
    CB7 = "cb7"
    CBT = "cbt"
    PDF = "pdf"
    EPUB = "epub"


class MatchConfidence(enum.StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNMATCHED = "unmatched"
    MANUAL = "manual"


class LibraryFileStorageMode(enum.StrEnum):
    """Whether Pullbox owns an artifact or references a user-owned file."""

    MANAGED = "managed"
    REFERENCED = "referenced"


class LibraryRootPolicySource(enum.StrEnum):
    """Origin of an explicit complete naming policy for one library root."""

    GLOBAL_DEFAULT = "global_default"
    IMPORT_ADOPTION = "import_adoption"
    MANUAL = "manual"


class LibraryFile(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "library_files"
    __table_args__ = (
        Index("ix_library_files_path", "file_path", unique=True),
        Index("ix_library_files_match", "match_confidence"),
        Index("ix_library_files_issue", "issue_id"),
        Index("ix_library_files_copy_issue", "copy_issue_id"),
        CheckConstraint(
            "copy_issue_id IS NULL OR (issue_id IS NULL AND storage_mode = 'referenced')",
            name="ck_library_file_copy",
        ),
    )

    # File information
    file_path: Mapped[str] = mapped_column(String(1000), nullable=False, unique=True)
    file_name: Mapped[str] = mapped_column(String(500), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)
    file_format: Mapped[FileFormat] = mapped_column(SQLAlchemyEnum(FileFormat))
    file_hash: Mapped[str | None] = mapped_column(String(64))
    file_modified_at: Mapped[datetime] = mapped_column(UTCDateTime)

    # Matching
    match_confidence: Mapped[MatchConfidence] = mapped_column(
        SQLAlchemyEnum(MatchConfidence), default=MatchConfidence.UNMATCHED
    )

    # Parsed metadata (from filename/ComicInfo.xml before matching)
    parsed_series: Mapped[str | None] = mapped_column(String(500))
    parsed_issue_number: Mapped[float | None] = mapped_column(Float)
    parsed_year: Mapped[int | None] = mapped_column(Integer)
    parsed_publisher: Mapped[str | None] = mapped_column(String(255))
    has_comicinfo: Mapped[bool] = mapped_column(default=False)

    # Naming audit snapshot captured when the file was placed.
    naming_snapshot: Mapped[dict] = mapped_column(  # type: ignore[type-arg]
        JSON, default=dict, server_default="{}", nullable=False
    )
    # Opaque pre-write documents, never loaded by ordinary library queries.
    original_metadata: Mapped[dict[str, str] | None] = mapped_column(
        JSON(none_as_null=True), deferred=True, deferred_raiseload=True
    )
    storage_mode: Mapped[LibraryFileStorageMode] = mapped_column(
        SQLAlchemyEnum(
            LibraryFileStorageMode,
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
            native_enum=False,
            create_constraint=True,
        ),
        default=LibraryFileStorageMode.MANAGED,
        server_default=LibraryFileStorageMode.MANAGED.value,
        nullable=False,
    )
    source_signature: Mapped[dict] = mapped_column(  # type: ignore[type-arg]
        JSON, default=dict, server_default="{}", nullable=False
    )

    # Foreign keys
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"))
    # Extra copies are read-only references, never primary acquisition or write targets.
    copy_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))

    library_root_id: Mapped[int] = mapped_column(
        ForeignKey("library_roots.id", ondelete="RESTRICT")
    )

    # Relationships
    issue: Mapped[Issue | None] = relationship(
        back_populates="library_file", foreign_keys=[issue_id]
    )
    library_root: Mapped[LibraryRoot] = relationship(back_populates="files")

    @hybrid_property
    def is_matched(self) -> bool:
        """A score describes evidence, not an assignment."""
        return self.issue_id is not None or self.copy_issue_id is not None

    @is_matched.inplace.expression
    @classmethod
    def _matched_expression(cls) -> ColumnElement[bool]:
        return cls.issue_id.is_not(None) | cls.copy_issue_id.is_not(None)


class LibraryRoot(Base, IdentityMixin, TimestampMixin):
    __tablename__ = "library_roots"
    __table_args__ = (
        Index(
            "uq_library_roots_default_managed_destination",
            "is_default_managed_destination",
            unique=True,
            sqlite_where=text("is_default_managed_destination = 1"),
            postgresql_where=text("is_default_managed_destination"),
        ),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    path: Mapped[str] = mapped_column(String(1000), nullable=False, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_referenced_registrations: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="1",
        nullable=False,
    )
    allow_managed_writes: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="1",
        nullable=False,
    )
    is_default_managed_destination: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
        nullable=False,
    )
    last_scan_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_scan_duration_seconds: Mapped[float | None] = mapped_column(Float)
    last_scan_files_found: Mapped[int | None] = mapped_column(Integer)

    # Relationships
    files: Mapped[list[LibraryFile]] = relationship(
        back_populates="library_root", passive_deletes="all"
    )
    series: Mapped[list[Series]] = relationship(
        back_populates="library_root",
        foreign_keys="Series.library_root_id",
        passive_deletes="all",
    )
    preferred_series: Mapped[list[Series]] = relationship(
        back_populates="preferred_library_root",
        foreign_keys="Series.preferred_library_root_id",
        passive_deletes="all",
    )
    naming_policy: Mapped[LibraryRootPolicy | None] = relationship(
        back_populates="library_root",
        cascade="all, delete-orphan",
        uselist=False,
    )


class LibraryRootPolicy(Base, IdentityMixin, TimestampMixin):
    """Complete explicit naming policy owned by exactly one library root."""

    __tablename__ = "library_root_policies"

    library_root_id: Mapped[int] = mapped_column(
        ForeignKey("library_roots.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    series_path_template: Mapped[str] = mapped_column(String(1024), nullable=False)
    comic_file_template: Mapped[str] = mapped_column(String(1024), nullable=False)
    annual_file_template: Mapped[str] = mapped_column(String(1024), nullable=False)
    non_standard_file_template: Mapped[str] = mapped_column(String(1024), nullable=False)
    single_non_standard_file_template: Mapped[str] = mapped_column(String(1024), nullable=False)
    replace_illegal_characters: Mapped[bool] = mapped_column(Boolean, nullable=False)
    colon_replacement: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[LibraryRootPolicySource] = mapped_column(
        SQLAlchemyEnum(
            LibraryRootPolicySource,
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
            native_enum=False,
            create_constraint=True,
        ),
        nullable=False,
    )
    source_import_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("import_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    library_root: Mapped[LibraryRoot] = relationship(back_populates="naming_policy")

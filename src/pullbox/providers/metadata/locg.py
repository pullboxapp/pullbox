"""LOCG discovery and reviewed catalog selections. Search hits alone cannot be added."""

import hashlib
import json
import math
import re
import secrets
import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Callable, Hashable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from pullbox.core import metadata_cache_metrics as metrics
from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.metadata_scheduling import ProviderLane
from pullbox.providers.metadata.locg_contents import (
    MAX_ALTERNATE_COVERS,
    MAX_CREATOR_EVIDENCE,
    MAX_DESCRIPTION,
    restore_story_choices,
)
from pullbox.schemas.creator import CreatorEvidence
from pullbox.schemas.metadata_catalog import CatalogCover, LocgContent
from pullbox.schemas.metadata_credits import MetadataCredits
from pullbox.schemas.metadata_issue_universes import IssueUniverseList
from pullbox.schemas.metadata_labels import CharacterList, MetronTitleList
from pullbox.schemas.metadata_sources import MAX_INDEXED_CONTENTS

if TYPE_CHECKING:
    from pullbox.services.locg_cache import LocgStore

SEARCH_ROW_LIMIT = 1000
CATALOG_ROW_LIMIT = 1000
DETAIL_BYTE_LIMIT = 5 * 1024 * 1024
CATALOG_TTL = timedelta(hours=24)
_PREVIEW_PAGE_SIZE = 200

_Id = Annotated[int, Field(gt=0, lt=2**63)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class _Row(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    id: _Id
    title: _Text
    year: int | None = Field(default=None, ge=1000, le=9999)
    # Card decoration is not part of the catalog or edition approval fingerprint.
    cover_id: _Id | None = Field(default=None, exclude=True)


class SeriesOverview(BaseModel):
    """Unlike search cards, a verified series page can supply these fields."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    year_end: int | None = Field(default=None, ge=1000, le=9999)
    language: str | None = Field(default=None, pattern="^[a-z]{2}$")
    genres: str | None = Field(default=None, max_length=32767)
    keywords: str | None = Field(default=None, max_length=32767)
    archive_format: str | None = Field(default=None, pattern="^Limited Series$")


class SeriesHit(_Row):
    overview: SeriesOverview | None = Field(default=None, exclude_if=lambda value: value is None)
    publisher: _Text | None = None
    issue_count: int | None = Field(default=None, gt=0, le=10000, exclude=True)
    slug: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$", exclude=True
    )


class IssueDetails(BaseModel):
    """Optional publisher information for display, not evidence of a match."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    parent_slug: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$",
        exclude_if=lambda value: value is None,
    )
    creator_credits: tuple[CreatorEvidence, ...] = Field(
        default=(), max_length=MAX_CREATOR_EVIDENCE, exclude_if=lambda v: not v
    )
    credits: MetadataCredits | None = Field(default=None, exclude_if=lambda v: v is None)
    characters: CharacterList | None = Field(default=None, exclude_if=lambda v: v is None)
    story_titles: MetronTitleList | None = Field(default=None, exclude_if=lambda v: v is None)
    contents: tuple[LocgContent, ...] = Field(
        default=(), max_length=MAX_INDEXED_CONTENTS, exclude_if=lambda v: not v
    )
    alternate_covers: tuple[CatalogCover, ...] = Field(
        default=(), max_length=MAX_ALTERNATE_COVERS, exclude_if=lambda v: not v
    )
    universes: IssueUniverseList | None = Field(default=None, exclude_if=lambda v: v is None)
    page_count: int | None = Field(default=None, gt=0, le=100000)
    release_date: str | None = None
    price: str | None = None
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION)
    foc_date: str | None = None
    edition_format: str | None = None
    cover_type: str | None = None
    distributor_sku: str | None = None
    upc: str | None = None
    isbn: str | None = None

    @model_validator(mode="before")
    @classmethod
    def restore_cached_contents(cls, value: object) -> object:
        return restore_story_choices(value)


class Publication(_Row):
    variant_of: _Id | None = None
    store_date: date | None = None
    slug: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,200}$", exclude=True)

    @property
    def catalog_kind(self) -> str:
        if self.format_label:
            return self.format_label
        return "Issue" if re.search(r"#\s*[+-]?\d", self.title) else "Other"

    @property
    def format_label(self) -> str | None:
        if self.variant_of is not None:
            return None
        title = self.title.casefold()
        if re.search(r"\bannual(?:\s+(?:\d{4}\s+)?#\s*\d+)?$", title):
            return "Annual"
        if "#" in title:
            return None
        if re.search(r"\bcompendium(?:\s+vol\.?\s+\d+)?(?:\s+(?:hc|tpb?))?$", title):
            return "Compendium"
        if re.search(r"\bdeluxe edition(?:\s+(?:hc|hardcover|tpb?))?$", title):
            return "Deluxe"
        if re.search(r"\b(?:ogn|graphic novel|gn)$", title):
            return "Graphic novel"
        if re.search(r"\bomnibus(?:\s+vol\.?\s+\d+)?(?:\s+(?:hc|hardcover|tpb?))?$", title):
            return "Omnibus"
        if re.search(r"\b(?:tpb?|trade paperback)$", title):
            return "Trade paperback"
        if re.search(r"\b(?:hc(?: premiere(?: hardcover)?)?|hardcover)$", title):
            return "Hardcover"
        if _VOLUME.fullmatch(" ".join(title.split())):
            return "Volume"
        return None

    def matches_issue(self, number: str) -> bool:
        if self.variant_of or self.format_label:
            return False
        try:
            return _designation(self)[1] == number
        except CatalogPreviewError:
            return False


class LinkedPublication(Publication):
    """A saved address, where the local series title may differ from LOCG's."""

    expected_number: _Text = Field(exclude=True)


class EditionDetail(Publication):
    """An individually confirmed book, not a numbered issue in its parent's catalog.

    Keep the exact discovery title for heading verification. Unlike LinkedPublication,
    an alternative parent-title + issue-number heading must never match this book.
    """

    parent_id: _Id
    local_number: _Text

    @model_validator(mode="after")
    def check_edition(self) -> "EditionDetail":
        if not self.slug or self.variant_of:
            raise ValueError("Missing primary LOCG edition evidence.")
        return self

    @property
    def format_label(self) -> None:
        # Only discovery rows are classified for separation from a regular catalog.
        return None

    def matches_issue(self, number: str) -> bool:
        return number == self.local_number


class _Page[T: _Row](BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    items: tuple[T, ...] = Field(max_length=SEARCH_ROW_LIMIT)
    total: int = Field(ge=0)
    more: bool = False

    @model_validator(mode="after")
    def check_page(self) -> "_Page[T]":
        if len({row.id for row in self.items}) != len(self.items):
            raise ValueError("Duplicate LOCG row")
        if self.more:
            # Discovery can report only the current page size. Keep "more" authoritative
            # for incomplete results; catalog offsets and totals are checked separately.
            if not 0 < len(self.items) <= self.total:
                raise ValueError("Invalid LOCG continuation")
        elif self.total != len(self.items):
            raise ValueError("Incomplete LOCG result")
        return self


class SeriesPage(_Page[SeriesHit]):
    pass


class PublicationPage(_Page[Publication]):
    series_id: _Id


class CatalogPreviewError(RuntimeError):
    """A safe explanation for an unavailable selection or continuation."""


class LocgResponseLimitError(CatalogPreviewError):
    """A local size limit rejected this lookup, not access to the provider."""


class LocgDetailTooLargeError(LocgResponseLimitError):
    """The local response cap applies to this issue, not to provider access."""

    def __init__(self) -> None:
        super().__init__(
            f"LOCG issue details exceeded the {DETAIL_BYTE_LIMIT // (1024 * 1024)} MiB limit. "
            "Only this lookup was skipped."
        )


class CatalogCacheMissError(Exception):
    """No complete verified catalog is available offline."""


class CatalogPendingError(Exception):
    """One live page finished. No partial selection may leave discovery."""

    def __init__(
        self, parent_id: int, checked: int, total: int | None, next_page: int, wait_seconds: int
    ):
        super().__init__("LOCG catalog in progress")
        self.progress = {
            "parent_id": str(parent_id),
            "checked": checked,
            "total": total,
            "next_page": next_page,
            "wait_seconds": wait_seconds,
        }


class LocgProxyError(CatalogPreviewError):
    """A local configuration change, not a failed lookup or an access denial."""


def denial_detail(confirmed: bool | None) -> str:
    if confirmed is None:
        return "No challenge information was recorded for this request."
    if confirmed:
        return "Cloudflare confirmed a browser challenge."
    return "No challenge was confirmed. The reason for the denial is unknown."


def denial_message(status: int, confirmed: bool | None) -> str:
    detail = f" {denial_detail(confirmed)}" if status == 403 else ""
    return (
        f"LOCG returned HTTP {status}.{detail} Live lookups stopped. "
        "Verify access before resuming in Settings > Metadata."
    )


class LocgDeniedError(CatalogPreviewError):
    def __init__(
        self, status: int | None, message: str, *, challenge_confirmed: bool | None = None
    ):
        self.status = status
        self.challenge_confirmed = challenge_confirmed
        super().__init__(message)


class StaleCatalogCursorError(ValueError):
    """A continuation cannot be used for another issue, link version or catalog."""


@dataclass(frozen=True, slots=True)
class CatalogProgress:
    checked: int
    cursor: str


class CatalogPage(BaseModel):
    """Offsets and totals refer to raw publications, including hidden variants."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    series_id: _Id
    offset: int = Field(ge=0)
    items: tuple[Publication, ...] = Field(max_length=CATALOG_ROW_LIMIT)
    total: int | None = Field(default=None, ge=0)
    more: bool = False
    lazy: bool = False

    @model_validator(mode="after")
    def check_page(self) -> "CatalogPage":
        size = len(self.items)
        end = self.offset + size
        unique = len({item.id for item in self.items})
        problems = []
        if unique != size:
            problems.append(
                f"LOCG returned {size} rows but only {unique} distinct publication IDs."
            )
        if self.more and not size:
            problems.append("LOCG offered another page without returning any rows.")
        elif self.total is not None:
            if end > self.total:
                problems.append(f"The {end} rows exceed the reported total of {self.total}.")
            elif self.more and end == self.total:
                problems.append(f"LOCG offered another page after all {end} reported rows.")
            elif not self.more and end < self.total:
                problems.append(f"LOCG offered no next page after {end} of {self.total} rows.")
        if problems:
            # Only expose validated counts, never raw provider data or a validation traceback.
            variants = sum(row.variant_of is not None for row in self.items)
            unit = "variant" if variants == 1 else "variants"
            problems.append(f"This page includes {variants} {unit}.")
            raise CatalogPreviewError(" ".join(problems))
        return self


@dataclass(frozen=True, slots=True)
class CatalogPreview:
    series: SeriesHit
    items: tuple[Publication, ...]
    issue_count: int
    edition_count: int
    variant_count: int
    page: int
    has_next: bool
    complete: bool
    notice: str
    ready_for_review: bool


@dataclass(frozen=True, slots=True)
class CatalogIssue:
    id: int
    number: float
    text: str
    slug: str | None = field(default=None, repr=False, compare=False)
    store_date: date | None = None
    publication: Publication | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class CheckedIssue:
    observation: tuple[datetime, IssueDetails]
    slug: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class CatalogSelection:
    series: SeriesHit
    issues: tuple[CatalogIssue, ...]
    revision: str
    publication: Publication | None = None
    edition_ids: tuple[int, ...] = ()
    volume_format: str | None = None
    ambiguous_volumes: tuple[str, ...] = ()

    @property
    def title(self) -> str:
        return self.publication.title if self.publication else self.series.title

    @property
    def year(self) -> int | None:
        return self.publication.year if self.publication else self.series.year


def _designation(row: Publication) -> tuple[float, str]:
    match = re.fullmatch(r"[^#]*#\s*([+-]?\d+(?:\.\d+)?(?:-?[a-zA-Z]+)?)", row.title)
    if not match:
        raise CatalogPreviewError(
            "LOCG returned an unrecognized issue designation. No issues were added."
        )
    try:
        return parse_issue_number_text(match[1])
    except ValueError as exc:
        raise CatalogPreviewError("LOCG returned an unsupported issue number.") from exc


def _edition_designation(row: Publication) -> tuple[float, str]:
    # Annuals keep their number. A collected book is one publication, not its contents.
    match = re.search(r"#\s*(\d+)$", row.title) if row.format_label == "Annual" else None
    try:
        return parse_issue_number_text(match[1] if match else "1")
    except ValueError as exc:
        raise CatalogPreviewError("Unsupported annual number.") from exc


_BOOK_WORDS = (
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
)
_BOOK_LABEL = (
    rf"(?:book|vol(?:ume)?\.?)(?:\s+|(?=[0-9]))(?P<number>[0-9]{{1,5}}|{'|'.join(_BOOK_WORDS)})\b"
)
_VOLUME = re.compile(
    rf"(?P<stem>.+?)\s+{_BOOK_LABEL}"
    r"(?:\s+(?:gn|ogn|graphic novel|omnibus|compendium|deluxe edition|"
    r"tpb?|trade paperback|hc|hardcover))*$"
)


def _volume_key(row: Publication) -> tuple[str, str] | None:
    if not row.slug or row.format_label in (None, "Annual"):
        return None
    match = _VOLUME.fullmatch(" ".join(row.title.casefold().split()))
    if not match or re.search(rf"\b{_BOOK_LABEL}", match["stem"]):
        return None
    stem = match["stem"].rstrip(" -:\u2013\u2014")
    raw = match["number"]
    number = int(raw) if raw.isdigit() else _BOOK_WORDS.index(raw) + 1
    return (stem, str(number)) if stem and number else None


def volume_number(row: Publication) -> str | None:
    """Volume designations apply only within a collected run, not to standalone adds."""
    key = _volume_key(row)
    return key[1] if key else None


def volume_format(row: Publication) -> str | None:
    if not volume_number(row):
        return None
    title = row.title.casefold()
    for pattern, label in (
        (r"\b(?:ogn|gn|graphic novel)\b", "Graphic novel"),
        (r"\bomnibus\b", "Omnibus"),
        (r"\bcompendium\b", "Compendium"),
        (r"\bdeluxe edition\b", "Deluxe"),
    ):
        if re.search(pattern, title):
            return label
    return row.format_label


def _volumes(rows: tuple[Publication, ...]) -> dict[str, list[Publication]]:
    """Only a complete, edition-only run can assign book numbers to issues."""
    result: dict[str, list[Publication]] = {}
    stem = None
    for row in rows:
        key = _volume_key(row)
        if not key or (stem is not None and stem != key[0]):
            return {}
        stem, number = key
        result.setdefault(number, []).append(row)
    return result if len(result) >= 2 else {}


def _select_volumes(
    volumes: dict[str, list[Publication]], linked: dict[str, str] | None
) -> tuple[list[CatalogIssue], tuple[str, ...]]:
    issues = []
    ambiguous = []
    for number, rows in volumes.items():
        row = rows[0]
        if len(rows) > 1:
            if linked is None:
                raise CatalogPreviewError(
                    f"LOCG lists multiple printings of volume {number}. "
                    "Review the editions separately."
                )
            if number not in linked:
                ambiguous.append(number)
                continue
            matches = [r for r in rows if str(r.id) == linked[number]]
            if len(matches) != 1:
                raise CatalogPreviewError("LOCG: the confirmed volume printing is missing.")
            row = matches[0]
        issues.append(CatalogIssue(row.id, float(number), number, row.slug, row.store_date, row))
    if not issues:
        raise CatalogPreviewError(
            "LOCG lists multiple printings. Use Link provider on each volume to review."
        )
    return issues, tuple(ambiguous)


@dataclass(slots=True)
class _Detail:
    checked: datetime
    value: IssueDetails | None
    # A preview predates its link. Once used by the editor, scope it to that link version.
    binding: Hashable | None = None


@dataclass(slots=True)
class _Catalog:
    expires: float
    refreshing: bool = False
    resume_generation: str | None = None
    generation: str = field(default_factory=lambda: secrets.token_hex(16))
    cache_generation: str = field(default_factory=lambda: secrets.token_hex(16))
    pages: list[tuple[Publication, ...]] = field(default_factory=list)
    ids: set[int] = field(default_factory=set)
    variant_parents: set[int] = field(default_factory=set)
    more: bool = True
    lazy: bool = False
    total: int | None = None
    failure: str = ""
    limit_reached: bool = False
    reviewed_count: int | None = None
    details: dict[int, _Detail] = field(default_factory=dict)

    def editor_cursor(self, external_id: str, number: str, binding: Hashable) -> str:
        # Never accept a raw page offset from the editor. The random generation is
        # unique per parent catalog, and every successful page advances len(ids).
        key = (self.generation, len(self.ids), external_id, number, binding)
        return hashlib.sha256(repr(key).encode()).hexdigest()

    def exact_issue(self, external_id: str, number: str) -> Publication | None:
        # Unlike discovery, both IDs are already confirmed. Never substitute another
        # record by number, or confuse a catalog row's variant with its base issue.
        hit = next((row for page in self.pages for row in page if str(row.id) == external_id), None)
        return hit if hit and hit.matches_issue(number) else None

    def append(self, page: CatalogPage, series_id: int) -> None:
        total = self.total if self.total is not None else page.total
        end = len(self.ids) + len(page.items)
        if (
            page.series_id != series_id
            or page.offset != len(self.ids)
            or (self.pages and page.lazy != self.lazy)
            or any(item.id in self.ids for item in page.items)
            or (page.total is not None and page.total != total)
            or (total is not None and (end > total or page.more != (end < total)))
        ):
            raise CatalogPreviewError(
                "LOCG returned overlapping or inconsistent pages. Earlier pages were kept."
            )
        # Keep the raw cursor separate from display pages. A variants-only response
        # still needs one page so the user can explicitly request the next offset.
        bases = (row for row in page.items if row.variant_of is None)
        self.pages.extend(list(batched(bases, _PREVIEW_PAGE_SIZE)) or [()])
        self.more = page.more
        self.lazy = page.lazy
        self.total = total
        self.ids.update(row.id for row in page.items)
        self.variant_parents.update(
            row.variant_of for row in page.items if row.variant_of is not None
        )

    def preview(self, series: SeriesHit, number: int) -> CatalogPreview:
        bases = {row.id: row for page in self.pages for row in page}
        issues = sum(row.catalog_kind == "Issue" for row in bases.values())
        notice = ""
        ready = False
        if self.more:
            notice = "More pages are available. Counts include only the pages loaded so far."
        elif not self.variant_parents.issubset(bases):
            notice = "Some variants have no matching issue in the list."
        elif not self.ids:
            notice = "LOCG did not list any publications for this series."
        else:
            ready = self.total is not None or self.lazy
            if self.total is None:
                notice = "All available pages loaded. LOCG did not provide a separate series total."
        if ready and not issues:
            volumes = _volumes(tuple(bases.values()))
            if volumes and all(len(group) == 1 for group in volumes.values()):
                issues = len(volumes)
        return CatalogPreview(
            series=series,
            items=self.pages[number - 1],
            issue_count=issues,
            edition_count=len(bases) - issues,
            variant_count=len(self.ids) - len(bases),
            page=number,
            has_next=number < len(self.pages) or self.more,
            complete=not notice,
            notice=notice,
            ready_for_review=ready and number == len(self.pages),
        )

    def _primary_rows(self, series: SeriesHit) -> tuple[Publication, ...]:
        # Lazy catalogs validate each raw page and its continuation flag. Never
        # infer a terminal page from the displayed (variant-filtered) row count.
        if (
            self.failure
            or not self.pages
            or not self.preview(series, len(self.pages)).ready_for_review
        ):
            raise CatalogPreviewError("LOCG could not verify the complete issue list.")
        if len(series.title) > 500 or len(series.publisher or "") > 255:
            raise CatalogPreviewError("The series or publisher name is too long to add.")
        return tuple(row for page in self.pages for row in page)

    def edition_rows(self, series: SeriesHit) -> tuple[Publication, ...]:
        # Avoid validating the whole catalog twice for ordinary numbered runs.
        if self.pages and self.pages[0] and not self.pages[0][0].format_label:
            return ()
        rows = self._primary_rows(series)
        return rows if all(row.format_label for row in rows) else ()

    def selection(
        self,
        series: SeriesHit,
        *,
        standalone: bool = False,
        reviewed: Publication | None = None,
        allow_volumes: bool = False,
        linked_volumes: dict[str, str] | None = None,
    ) -> CatalogSelection:
        bases = self._primary_rows(series)
        # Only an explicitly reviewed edition may select one printing among siblings.
        if reviewed is not None:
            exact = next((row for row in bases if row.id == reviewed.id), None)
            if (
                not standalone
                or not all(row.format_label for row in bases)
                or not exact
                or exact.model_dump() != reviewed.model_dump()
            ):
                raise CatalogPreviewError(
                    "LOCG: the confirmed edition changed or is missing. Review the issue link."
                )
            bases = (exact,)
        if standalone and len(bases) != 1:
            raise CatalogPreviewError(
                "LOCG: expected one primary publication. Review the series and issue links. "
                "No LOCG issues were added."
            )
        volumes = _volumes(bases) if allow_volumes or linked_volumes is not None else {}
        if linked_volumes is not None and not volumes and not allow_volumes:
            raise CatalogPreviewError(
                "LOCG could not verify numbered collected volumes. Check the series link."
            )
        ambiguous: tuple[str, ...] = ()
        collected_format = None
        if volumes:
            issues, ambiguous = _select_volumes(volumes, linked_volumes)
            formats = {volume_format(row) for row in bases}
            collected_format = next(iter(formats)) if len(formats) == 1 else "Volume"
        else:
            issues = []
            seen: set[str] = set()
            for row in bases:
                if row.format_label:
                    if not standalone:
                        continue
                    number, text = _edition_designation(row)
                else:
                    number, text = _designation(row)
                if text in seen:
                    raise CatalogPreviewError(
                        f"LOCG lists more than one primary issue #{text}. No issues were added."
                    )
                issues.append(CatalogIssue(row.id, number, text, row.slug, row.store_date, row))
                seen.add(text)
        if not issues:
            raise CatalogPreviewError(
                "LOCG lists no numbered issues or distinct collected volumes here. "
                "Review the series link or select an individual edition."
            )
        if len(issues) > 10000:
            raise CatalogPreviewError("Select a series with at most 10,000 numbered issues.")
        if not standalone:
            self.reviewed_count = len(issues)
        revision = hashlib.sha256(
            json.dumps(
                [
                    self.generation,
                    series.model_dump(),
                    [row.model_dump(mode="json") for row in bases],
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return CatalogSelection(
            series,
            tuple(issues),
            revision,
            edition_ids=()
            if standalone or volumes
            else tuple(row.id for row in bases if row.format_label),
            volume_format=collected_format,
            ambiguous_volumes=ambiguous,
        )


class LocgReader(Protocol):
    """One grouped search or one query scoped to an explicitly identified parent."""

    @property
    def spacing_remaining(self) -> int: ...

    async def aclose(self) -> None: ...

    async def series(self, query: str, *, offset: int | None = None) -> SeriesPage: ...

    async def standard_series(self, query: str) -> SeriesPage: ...

    async def series_details(self, series_id: int, slug: str) -> SeriesHit | None: ...

    async def issue_details(self, series_id: int, row: Publication) -> IssueDetails | None: ...

    async def thumbnail(self, cover_id: int) -> bytes | None: ...
    async def library_cover(self, cover_id: int) -> bytes | None: ...
    async def character_portrait(self, character_id: int) -> bytes | None: ...
    async def creator_portrait(self, creator_id: int) -> bytes | None: ...

    def cached_thumbnail(self, cover_id: int) -> bytes | None: ...

    async def publications(self, query: str, series_id: int) -> PublicationPage: ...

    async def catalog(self, series_id: int, offset: int) -> CatalogPage: ...


class LocgPausedError(RuntimeError):
    """A temporary local limit or provider pause, never a rejected identity."""

    def __init__(
        self,
        seconds: float,
        *,
        hourly: bool = False,
        status: int | None = None,
        priority: bool = False,
    ):
        self.status = status
        self.seconds = seconds
        self.hourly = hourly
        self.priority = priority
        reason = " at the hourly request limit" if hourly else ""
        minutes = max(1, math.ceil(seconds / 60))
        unit = "minute" if minutes == 1 else "minutes"
        super().__init__(f"LOCG lookups are paused{reason}. Try again in {minutes} {unit}.")


@dataclass(frozen=True, slots=True)
class Group:
    series: SeriesHit
    publications: PublicationPage | None = None
    failed: bool = False

    @property
    def title(self) -> str:
        return self.series.title

    @property
    def year_start(self) -> int | None:
        return self.series.year

    @property
    def editions(self) -> tuple[tuple[Publication, str], ...]:
        """Only matching non-variant editions get their own result cards."""
        if self.publications is None:
            return ()
        return tuple((row, label) for row in self.publications.items if (label := row.format_label))


@dataclass(frozen=True, slots=True)
class Discovery:
    groups: tuple[Group, ...] = ()
    notice: str = ""
    count_ticket: str = field(default="", compare=False)
    more_ticket: str = field(default="", compare=False)


def _in_title(query: str, title: str) -> bool:
    def words(value: str) -> Counter[str]:
        return Counter(re.findall(r"\w+", value.casefold()))

    needle = words(query)
    return bool(needle) and needle <= words(title)


@dataclass(slots=True)
class _Entry:
    query: str
    items: tuple[SeriesHit, ...]
    more: bool
    expires: float
    cursor: str = field(default_factory=lambda: secrets.token_hex(16))
    editions: dict[int, PublicationPage] = field(default_factory=dict)
    failed: dict[int, str] = field(default_factory=dict)
    generation: str = field(default_factory=lambda: secrets.token_hex(16))
    counts: dict[int, int] | None = None

    def count_query(self) -> str:
        # A grouped count is the number matching the query, not necessarily the
        # series size. Never count an issue-number or issue-subtitle search.
        title = self.query.partition("#")[0].strip()
        if len(title) >= 2 and any(_in_title(title, s.title) for s in self.items):
            return title
        if len(self.items) == 1:
            title = self.items[0].title
            if 2 <= len(title) <= 120 and "#" not in title:
                return title
        return ""

    def target(self, year: int | None) -> int | None:
        """Expand at most one unambiguous parent. Never fan out a broad search."""
        if self.more:
            return None
        rows = [s for s in self.items if year is None or s.year == year]
        if len(rows) == 1:
            return rows[0].id

        def normalized(value: str) -> str:
            return " ".join(re.findall(r"\w+", value.casefold())).removeprefix("the ")

        title = normalized(self.query)
        exact = [s.id for s in rows if title and normalized(s.title) == title]
        return exact[0] if len(exact) == 1 else None

    def edition(self, series: SeriesHit, publication_id: int) -> CatalogSelection:
        page = self.editions.get(series.id)
        row = next((r for r in page.items if r.id == publication_id), None) if page else None
        if (
            not row
            or not row.format_label
            or len(row.title) > 500
            or len(series.publisher or "") > 255
        ):
            raise CatalogPreviewError("This edition could not be verified. Search again.")
        number, text = _edition_designation(row)
        revision = hashlib.sha256(
            json.dumps(
                [self.generation, series.model_dump(), row.model_dump(mode="json")], sort_keys=True
            ).encode()
        ).hexdigest()
        return CatalogSelection(
            series,
            (CatalogIssue(row.id, number, text, store_date=row.store_date),),
            revision,
            publication=row,
        )


class LocgDiscovery:
    """One instance per configured reader. No credentials, markup or ownership in cache."""

    def __init__(
        self,
        reader: LocgReader,
        *,
        clock: Callable[[], float] = time.monotonic,
        store: "LocgStore | None" = None,
    ):
        self.store = store
        self._reader = reader
        self._clock = clock
        self._cache: OrderedDict[str, _Entry] = OrderedDict()
        self._catalogs: OrderedDict[int, _Catalog] = OrderedDict()
        self._lane = ProviderLane(exclusive=True)

    async def aclose(self) -> None:
        await self._reader.aclose()

    def clear_responses(self) -> None:
        self._cache = OrderedDict()
        self._catalogs.clear()

    @asynccontextmanager
    async def _cache_turn(self) -> AsyncIterator[None]:
        async with self._lane.turn():
            with self.store.lookup() if self.store else nullcontext():
                yield

    async def _check_access_hold(self) -> None:
        # Cache hits remain usable while paused. The transport still reserves
        # and rechecks the budget immediately before each actual request.
        if self.store and (usage := await self.store.diagnostics()).hold:
            raise LocgDeniedError(
                usage.last_status, usage.message, challenge_confirmed=usage.challenge_confirmed
            )

    def _current(self, key: str) -> _Entry | None:
        entry = self._cache.get(key)
        if entry is not None and self._clock() >= entry.expires:
            self._cache.pop(key)
            return None
        return entry

    def selection(
        self, query: str, series_id: int, publication_id: int | None = None
    ) -> CatalogSelection:
        """Revalidate entirely from the reviewed search and catalog, never the network."""
        entry = self._current(" ".join(query.split()).casefold())
        current = self._catalogs.get(series_id)
        if entry:
            for series in entry.items:
                if series.id == series_id:
                    if publication_id is not None:
                        return entry.edition(series, publication_id)
                    if current and self._clock() < current.expires:
                        return current.selection(series, allow_volumes=True)
        raise CatalogPreviewError("The LOCG preview expired. Search again and review the issues.")

    def reviewed_edition(self, query: str, series_id: int, publication_id: int) -> CatalogSelection:
        """Link-only fallback for a book filed without a recognizable format suffix."""
        entry = self._current(" ".join(query.split()).casefold())
        series, generation = self.link_series(query, series_id)
        editions = entry.editions.get(series_id) if entry else None
        if editions and not editions.more and not any(p.format_label for p in editions.items):
            catalog = self._catalogs.get(series_id)
            if (
                catalog
                and self._clock() < catalog.expires
                and not catalog.failure
                and catalog.pages
            ):
                page = catalog.preview(series, 1)
                if page.ready_for_review and len(page.items) == 1:
                    row = page.items[0]
                    if row.id == publication_id and row.slug and not row.variant_of:
                        number, text = (
                            _designation(row)
                            if "#" in row.title and not row.format_label
                            else _edition_designation(row)
                        )
                        revision = hashlib.sha256(
                            f"{generation}:{catalog.generation}:{row.id}".encode()
                        ).hexdigest()
                        return CatalogSelection(
                            series,
                            (CatalogIssue(row.id, number, text, store_date=row.store_date),),
                            revision,
                            publication=row,
                        )
            raise CatalogPreviewError(
                "LOCG could not verify a single primary publication. No match was made."
            )
        return self.selection(query, series_id, publication_id)

    def cached_cover(self, selection: CatalogSelection) -> bytes | None:
        """Do not substitute the parent artwork for an edition with no cover."""
        key = (selection.publication or selection.series).cover_id
        return self._reader.cached_thumbnail(key) if key else None

    async def check_metadata(self) -> None:
        """Require a parsed provider response, not a particular catalog listing."""
        async with self._cache_turn():
            await self._check_access_hold()
            await self._reader.series("Absolute Superman")

    async def library_cover(self, cover_id: int) -> bytes | None:
        """Internal only; the cache worker has checked the library's verified issue link."""
        return await self._reader.library_cover(cover_id)

    async def character_portrait(self, character_id: int) -> bytes | None:
        return await self._reader.character_portrait(character_id)

    async def creator_portrait(self, creator_id: int) -> bytes | None:
        return await self._reader.creator_portrait(creator_id)

    async def thumbnail(self, cover_id: int) -> bytes | None:
        """Only recent series and standalone edition cards authorize a CDN read."""
        for entry in self._cache.values():
            if self._clock() >= entry.expires:
                continue
            if any(s.cover_id == cover_id for s in entry.items) or any(
                p.cover_id == cover_id and p.format_label
                for page in entry.editions.values()
                for p in page.items
            ):
                return await self._reader.thumbnail(cover_id)
        return None

    def _counts(self, entry: _Entry) -> dict[int, int]:
        counts = dict(entry.counts or {})
        for row in entry.items:
            catalog = self._catalogs.get(row.id)
            if catalog and catalog.expires > self._clock() and catalog.reviewed_count:
                counts[row.id] = catalog.reviewed_count
        return counts

    async def series_counts(self, ticket: str) -> dict[int, int]:
        """One optional, paced title lookup for the entire search, never one per card."""
        async with self._cache_turn():
            entry = next((item for item in self._cache.values() if item.generation == ticket), None)
            if not entry or entry.expires <= self._clock():
                return {}
            query = entry.count_query()
            if entry.counts is None and query:
                entry.counts = {}
                try:
                    cached = await self.store.search(query, standard=True) if self.store else None
                    if cached:
                        page, left = cached
                        entry.expires = min(entry.expires, self._clock() + left)
                    else:
                        page = await self._reader.standard_series(query)
                        if self.store:
                            await self.store.save_search(query, page, standard=True)
                except (OSError, ValueError, RuntimeError):
                    return self._counts(entry)
                by_id = {hit.id: hit for hit in page.items}
                for row in entry.items:
                    hit = by_id.get(row.id)
                    if (
                        hit
                        and hit.issue_count
                        and hit.title == row.title
                        and hit.year == row.year
                        and _in_title(query, row.title)
                    ):
                        entry.counts[row.id] = hit.issue_count
            return self._counts(entry)

    def _result(
        self, entry: _Entry, selected: int | None = None, *, allow_counts: bool = False
    ) -> Discovery:
        counts = self._counts(entry)
        groups = tuple(
            Group(
                row.model_copy(update={"issue_count": counts[row.id]}) if row.id in counts else row,
                entry.editions.get(row.id),
                row.id in entry.failed,
            )
            for row in entry.items
            if selected is None or selected == row.id
        )
        notices = []
        if entry.more and selected is None:
            notices.append("LOCG returned more series. Narrow your search or load more results.")
        elif len(groups) > 1 and not entry.editions and not entry.failed:
            notices.append(
                "For LOCG annuals and collections, narrow the title or add the series "
                "start year in parentheses."
            )
        if any(g.publications and g.publications.more for g in groups):
            notices.append("LOCG returned additional editions. Only the first page is shown.")
        for group in groups:
            if reason := entry.failed.get(group.series.id):
                notices.append(reason)
                break
        needs_counts = (
            allow_counts
            and entry.counts is None
            and not entry.failed
            and any(g.series.id not in counts for g in groups)
            and entry.count_query()
        )
        more = entry.cursor if entry.more and selected is None and len(entry.items) < 10000 else ""
        return Discovery(groups, " ".join(notices), entry.generation if needs_counts else "", more)

    async def more_series(self, query: str, ticket: str) -> Discovery:
        """Append exactly one provider page, never an offset supplied by the client."""
        key = " ".join(query.split()).casefold()
        async with self._cache_turn():
            entry = self._current(key)
            if not entry or not entry.more or entry.cursor != ticket or len(entry.items) >= 10000:
                raise CatalogPreviewError("The LOCG search changed or expired. Search again.")
            ids = [row.id for row in entry.items]
            # Never splice a saved page into a different ordering of the same query.
            prior = hashlib.sha256(json.dumps(ids).encode()).hexdigest()
            saved = await self.store.search(entry.query, continuation=prior) if self.store else None
            if saved:
                page, left = saved
                entry.expires = min(entry.expires, self._clock() + left)
            else:
                await self._check_access_hold()
                try:
                    page = await self._reader.series(entry.query, offset=len(ids))
                except (LocgPausedError, CatalogPreviewError):
                    raise
                except (OSError, RuntimeError, ValueError):
                    raise CatalogPreviewError(
                        "The next LOCG page is unavailable. Earlier results are unchanged."
                    ) from None
            if self._current(key) is not entry:
                raise CatalogPreviewError("The LOCG search expired. Search again.")
            if not page.items or not set(ids).isdisjoint(row.id for row in page.items):
                raise CatalogPreviewError(
                    "LOCG returned an empty or overlapping page. Earlier results are unchanged."
                )
            if len(ids) + len(page.items) > 10000:
                raise CatalogPreviewError("Narrow your LOCG search to fewer than 10,000 results.")
            if self.store and not saved:
                await self.store.save_search(entry.query, page, continuation=prior)
            entry.items += page.items
            entry.more = page.more
            entry.cursor = secrets.token_hex(16)
            return self._result(entry)

    async def catalog(
        self, query: str, series_id: int, page: int, *, stepwise: bool = False
    ) -> CatalogPreview:
        """Read one requested page; only the server may advance the raw offset."""
        async with self._cache_turn():
            entry = self._current(" ".join(query.split()).casefold())
            series = (
                next((row for row in entry.items if row.id == series_id), None) if entry else None
            )
            if series is None:
                raise CatalogPreviewError("Search again before previewing this series.")
            return await self._catalog_page(series, page, stepwise=stepwise)

    async def linked_catalog(
        self, parent: SeriesHit, page: int, *, stepwise: bool = False
    ) -> int | None:
        """Check one page, skipping all cached display pages for this verified parent."""
        async with self._cache_turn():
            await self._catalog_page(parent, page, stepwise=stepwise)
            current = self._catalogs[parent.id]
            return len(current.pages) + 1 if current.more else None

    async def _complete_catalog(
        self, parent: SeriesHit, *, stepwise: bool, refresh: bool = False, cache_only: bool = False
    ) -> _Catalog:
        """Finish the selected parent's raw pages, not a keyword or issue-detail search."""
        async with self._cache_turn():
            if refresh:
                previous = self._catalogs.get(parent.id)
                if not (
                    previous
                    and previous.refreshing
                    and previous.more
                    and not previous.failure
                    and previous.expires > self._clock()
                ):
                    current = _Catalog(self._clock() + CATALOG_TTL.total_seconds(), refreshing=True)
                    self._catalogs[parent.id] = current
                    self._catalogs.move_to_end(parent.id)
                    if len(self._catalogs) > 8:
                        self._catalogs.popitem(last=False)
                    if self.store and stepwise:
                        current.resume_generation = await self.store.pending_refresh(parent.id)
            page = 1
            while True:
                await self._catalog_page(parent, page, stepwise=stepwise, cache_only=cache_only)
                current = self._catalogs[parent.id]
                if not current.more:
                    break
                page = len(current.pages) + 1
        if (
            current.failure
            or current.expires <= self._clock()
            or not current.preview(parent, len(current.pages)).ready_for_review
        ):
            raise CatalogPreviewError("LOCG could not verify the complete issue list.")
        return current

    async def refresh_catalog(
        self,
        parent: SeriesHit,
        *,
        stepwise: bool = False,
        revalidate: bool = True,
        cache_only: bool = False,
        standalone: bool = False,
        reviewed: Publication | None = None,
        linked_volumes: dict[str, str] | None = None,
        allow_volumes: bool = False,
    ) -> CatalogSelection:
        """As with Add Series, ambiguous or unsupported primary issues block additions."""
        return (
            await self._complete_catalog(
                parent,
                stepwise=stepwise,
                refresh=revalidate and not cache_only,
                cache_only=cache_only,
            )
        ).selection(
            parent,
            standalone=standalone,
            reviewed=reviewed,
            linked_volumes=linked_volumes,
            allow_volumes=allow_volumes,
        )

    async def linking_publications(
        self, parent: SeriesHit, *, stepwise: bool = False, collected: bool = False
    ) -> dict[str, Publication]:
        current = await self._complete_catalog(parent, stepwise=stepwise)
        volumes = _volumes(current.edition_rows(parent))
        if collected or volumes:
            return {n: items[0] for n, items in volumes.items() if len(items) == 1}
        # A duplicate designation cannot authorize either printing. Other unique
        # siblings can still be linked, unlike Add Series which needs every row.
        by_number: dict[str, Publication | None] = {}
        for group in current.pages:
            for row in group:
                if row.format_label:
                    continue
                try:
                    _, number = _designation(row)
                except CatalogPreviewError:
                    continue
                by_number[number] = row if number not in by_number else None
        return {number: row for number, row in by_number.items() if row is not None}

    def catalog_store_date(self, parent: SeriesHit, number: str, external_id: str) -> date | None:
        current = self._catalogs.get(parent.id)
        if not current or current.failure or current.expires <= self._clock():
            return None
        hit = current.exact_issue(external_id, number)
        return hit.store_date if hit else None

    def has_link_catalog(self, parent: SeriesHit) -> bool:
        current = self._catalogs.get(parent.id)
        # An empty entry left by a denied first request is not catalog evidence.
        return bool(
            current and current.expires > self._clock() and (current.pages or current.failure)
        )

    def link_series(self, query: str, series_id: int) -> tuple[SeriesHit, str]:
        entry = self._current(" ".join(query.split()).casefold())
        if entry:
            for group in self._result(entry).groups:
                if group.series.id == series_id:
                    return group.series, entry.generation
        raise CatalogPreviewError("Search LOCG again before reviewing this series.")

    def linked_editions(
        self, parent: SeriesHit, number: str, *, collected: bool = False
    ) -> tuple[tuple[Publication, ...], str] | None:
        """Offer separate primary printings only for a complete edition-only catalog."""
        current = self._catalogs.get(parent.id)
        if current is None or self._clock() >= current.expires:
            raise CatalogPreviewError("Browse the linked LOCG series again.")
        rows = current.edition_rows(parent)
        if len(rows) > 10000:
            raise CatalogPreviewError("LOCG returned more than 10,000 primary editions.")
        if not rows:
            return None
        if collected:
            return tuple(_volumes(rows).get(number, ())), current.generation
        return (
            tuple(
                row
                for row in rows
                if row.slug and len(row.title) <= 500 and _edition_designation(row)[1] == number
            ),
            current.generation,
        )

    def link_issue(self, parent: SeriesHit, number: str) -> tuple[Publication | None, str]:
        current = self._catalogs.get(parent.id)
        if current is None or self._clock() >= current.expires:
            raise CatalogPreviewError("Browse the linked LOCG series again.")
        # Match only the complete catalog validated by Add Series, never a variant
        # or an issue from a partial page with a possible duplicate still unseen.
        selection = current.selection(parent)
        match = next((issue for issue in selection.issues if issue.text == number), None)
        if not match:
            return None, selection.revision
        return next(
            row for page in current.pages for row in page if row.id == match.id
        ), selection.revision

    async def linked_details(
        self, parent: SeriesHit, number: str, expected_id: str
    ) -> IssueDetails | None:
        """Only a unique match in the complete cached parent can spend a detail request."""
        async with self._cache_turn():
            hit, _ = self.link_issue(parent, number)
            if hit is None or str(hit.id) != expected_id:
                raise CatalogPreviewError("Browse LOCG again to review the exact numbered issue.")
            catalog = self._catalogs[parent.id]
            if not hit.slug:
                return None
            if hit.id not in catalog.details:
                try:
                    last = (
                        await self.store.detail(parent.id, number, expected_id)
                        if self.store
                        else None
                    )
                    if last and self.store:
                        await self.store.hit()
                        catalog.details[hit.id] = _Detail(*last)
                    else:
                        checked = datetime.now(UTC)
                        detail = await self._reader.issue_details(parent.id, hit)
                        catalog.details[hit.id] = _Detail(checked, detail)
                        if self.store and detail:
                            await self.store.save_detail(parent.id, hit, detail, checked)
                except (OSError, ValueError, RuntimeError):
                    # A missing detail is not a failed match. Don't retry on every click.
                    catalog.details[hit.id] = _Detail(datetime.now(UTC), None)
            return catalog.details[hit.id].value

    def cached_editor_issue(
        self, parent: SeriesHit, number: str, external_id: str, binding: Hashable
    ) -> tuple[datetime, IssueDetails] | None:
        catalog = self._catalogs.get(parent.id)
        if not catalog or self._clock() >= catalog.expires or catalog.failure:
            return None
        cached = catalog.details.get(int(external_id))
        if (
            not cached
            or not cached.value
            or (cached.binding is not None and cached.binding != binding)
            or not catalog.exact_issue(external_id, number)
        ):
            return None
        cached.binding = binding
        return cached.checked, cached.value

    async def recover_edition(self, parent: int, external_id: str) -> Publication:
        """Resolve a pre-address link from its exact parent only on an explicit read."""
        async with self._cache_turn():
            cached = await self.store.editions(parent) if self.store else None
            if cached:
                page = cached[0]
            else:
                await self._check_access_hold()
                page = await self._reader.publications("", parent)
                if self.store and page.series_id == parent:
                    await self.store.save_editions(page)
            if page.series_id == parent:
                for row in page.items:
                    if str(row.id) == external_id and row.format_label and row.slug:
                        return row
            raise CatalogPreviewError(
                "LOCG did not return the linked edition. Check its provider link."
            )

    async def editor_issue(
        self,
        parent: SeriesHit,
        number: str,
        external_id: str,
        binding: Hashable,
        *,
        revalidate: bool = False,
        cache_only: bool = False,
        cursor: str | None = None,
        linked: Publication | None = None,
        linked_only: bool = False,
    ) -> CheckedIssue | CatalogProgress | None:
        """An explicit fetch may read one missing catalog page and one exact issue."""
        async with self._cache_turn():
            if linked_only or isinstance(linked, EditionDetail):
                # Address recovery must never fall back to walking a catalog.
                if (
                    not isinstance(linked, (EditionDetail, LinkedPublication))
                    or (isinstance(linked, EditionDetail) and linked.parent_id != parent.id)
                    or not linked.slug
                    or str(linked.id) != external_id
                    or not linked.matches_issue(number)
                    or cursor
                ):
                    return None
                if self.store and not revalidate:
                    same = await self.store.detail(
                        parent.id, number, external_id, binding, bound_only=True
                    )
                    if same:
                        await self.store.hit()
                        return CheckedIssue(same)
                if cache_only:
                    return None
                await self._check_access_hold()
                checked = self.store.now() if self.store else datetime.now(UTC)
                detail = await self._reader.issue_details(parent.id, linked)
                if not detail:
                    return None
                if self.store:
                    await self.store.save_detail(parent.id, linked, detail, checked, binding)
                return CheckedIssue((checked, detail), linked.slug)
            catalog = self._catalogs.get(parent.id)
            if catalog and self._clock() >= catalog.expires:
                catalog = None
            if cursor is not None and (
                not catalog
                or not catalog.more
                or catalog.failure
                or cursor != catalog.editor_cursor(external_id, number, binding)
            ):
                raise StaleCatalogCursorError(
                    "The LOCG catalog or link changed. Fetch provider values again."
                )
            if not revalidate and (
                cached := self.cached_editor_issue(parent, number, external_id, binding)
            ):
                return CheckedIssue(cached)
            hit = (
                catalog.exact_issue(external_id, number)
                if catalog and not catalog.failure
                else None
            )
            if not hit and catalog and int(external_id) in catalog.ids:
                return None
            if self.store and not revalidate:
                # A concurrent tab may have completed this comparison while we waited.
                same = await self.store.detail(parent.id, number, external_id, binding)
                if same:
                    await self.store.hit()
                    return CheckedIssue(same)
            if cache_only:
                return None
            if not hit and not cursor and not (catalog and catalog.failure):
                if self.store:
                    hit = await self.store.locator(parent, number, external_id, linked)
                elif linked and str(linked.id) == external_id and linked.matches_issue(number):
                    hit = linked
            if not hit and catalog and catalog.failure:
                if catalog.limit_reached:
                    raise LocgResponseLimitError(catalog.failure)
                raise CatalogPreviewError("Check the LOCG series link and try again later.")
            if not hit and (not catalog or catalog.more):
                await self._catalog_page(parent, len(catalog.pages) + 1 if catalog else 1)
                catalog = self._catalogs[parent.id]
                hit = catalog.exact_issue(external_id, number)
            if not hit and catalog and catalog.more and int(external_id) not in catalog.ids:
                return CatalogProgress(
                    len(catalog.ids), catalog.editor_cursor(external_id, number, binding)
                )
            if not hit or not hit.slug:
                return None
            await self._check_access_hold()
            checked = self.store.now() if self.store else datetime.now(UTC)
            detail = await self._reader.issue_details(parent.id, hit)
            if not detail:
                return None
            if self.store:
                await self.store.save_detail(parent.id, hit, detail, checked, binding)
            if catalog and hit.id in catalog.ids:
                catalog.details[hit.id] = _Detail(checked, detail, binding)
            return CheckedIssue((checked, detail), hit.slug)

    async def _catalog_page(
        self, series: SeriesHit, page: int, *, stepwise: bool = False, cache_only: bool = False
    ) -> CatalogPreview:
        if self.store and self.store.cleared():
            raise CatalogPreviewError("The LOCG cache was cleared. Reopen the preview.")
        series_id = series.id
        current = self._catalogs.get(series_id)
        if current is None or self._clock() >= current.expires:
            if page != 1:
                raise CatalogPreviewError("Reopen the preview to start with the first page.")
            current = _Catalog(self._clock() + CATALOG_TTL.total_seconds())
            self._catalogs[series_id] = current
            if len(self._catalogs) > 8:
                self._catalogs.popitem(last=False)
        self._catalogs.move_to_end(series_id)
        if page < 1 or page > len(current.pages) + 1:
            raise CatalogPreviewError("Select the next available page.")
        if page > len(current.pages):
            if not current.more:
                raise CatalogPreviewError("There are no more pages for this series.")
            if not current.failure:
                try:
                    offset = len(current.ids)
                    saved = (
                        await self.store.page(series_id, offset, current.cache_generation)
                        if self.store and (not current.refreshing or current.resume_generation)
                        else None
                    )
                    if saved and current.refreshing and saved[1] != current.resume_generation:
                        saved = None
                    if saved:
                        chunk, current.cache_generation, left = saved
                        current.expires = min(current.expires, self._clock() + left)
                    elif cache_only:
                        raise CatalogCacheMissError
                    else:
                        current.resume_generation = None
                        await self._check_access_hold()
                        chunk = await self._reader.catalog(series_id, offset)
                    current.append(chunk, series_id)
                    if len(current.ids) > 100_000 or len(current.pages) > 1000:
                        raise LocgResponseLimitError("LOCG catalog exceeds the series link limit.")
                    if not saved and self.store:
                        await self.store.save_page(
                            chunk, current.cache_generation, refreshing=current.refreshing
                        )
                    if not saved and stepwise and current.more:
                        raise CatalogPendingError(
                            series_id,
                            len(current.ids),
                            current.total,
                            len(current.pages) + 1,
                            self._reader.spacing_remaining,
                        )
                except (LocgPausedError, LocgDeniedError, LocgProxyError):
                    raise
                except CatalogPreviewError as exc:
                    current.failure = str(exc)
                    current.limit_reached = isinstance(exc, LocgResponseLimitError)
                except (ValueError, RuntimeError, OSError):
                    current.failure = "LOCG could not verify this page. No issues were added."
            if current.failure:
                if current.limit_reached:
                    raise LocgResponseLimitError(current.failure)
                raise CatalogPreviewError(current.failure)
        if self._catalogs.get(series_id) is not current:
            raise CatalogPreviewError("The LOCG cache was cleared. Reopen the preview.")
        return current.preview(series, page)

    async def _series_entry(self, query: str, *, revalidate: bool = False) -> _Entry:
        """Share one bounded search across Add, Link and the editor under the reader lock."""
        key = query.casefold()
        if not revalidate and (entry := self._current(key)):
            metrics.hits["locg"] += 1
            return entry
        cache = self._cache
        cached = await self.store.search(query) if self.store and not revalidate else None
        if cached:
            page, left = cached
        else:
            await self._check_access_hold()
            page = await self._reader.series(query)
            left = CATALOG_TTL.total_seconds() if page.items else 15 * 60
            if self.store:
                await self.store.save_search(query, page)
        entry = _Entry(query, page.items, page.more, self._clock() + left)
        if len(cache) >= 32 and key not in cache:
            cache.popitem(last=False)
        cache[key] = entry
        return entry

    async def editor_series(
        self,
        title: str,
        external_id: str,
        *,
        remote: bool,
        revalidate: bool,
        slug: str | None = None,
    ) -> tuple[datetime, SeriesHit] | None:
        """Prefer an exact address. Title search is only a fallback for older links."""
        if remote and slug:
            if not re.fullmatch(r"[1-9][0-9]{0,18}", external_id):
                return None
            async with self._cache_turn():
                await self._check_access_hold()
                hit = await self._reader.series_details(int(external_id), slug)
            if not hit or str(hit.id) != external_id or not hit.overview:
                return None
            return (self.store.now() if self.store else datetime.now(UTC)), hit
        query = " ".join(title.split())[:120].strip()
        if len(query) < 2:
            raise CatalogPreviewError("LOCG needs a series title with at least two characters.")
        entry: _Entry | None
        if remote:
            async with self._cache_turn():
                entry = await self._series_entry(query, revalidate=revalidate)
        else:
            # Opening an editor never waits on the network lock or records a request.
            entry = self._current(query.casefold())
        if entry:
            rows, left = entry.items, entry.expires - self._clock()
        elif self.store and (cached := await self.store.search(query, count_hit=False)):
            page, left = cached
            rows = page.items
        else:
            return None
        now = self.store.now() if self.store else datetime.now(UTC)
        checked = now - CATALOG_TTL + timedelta(seconds=left)
        return next(((checked, row) for row in rows if str(row.id) == external_id), None)

    async def search(
        self,
        query: str,
        *,
        cached_only: bool = False,
        series_only: bool = False,
        selected: int | None = None,
        year: int | None = None,
    ) -> Discovery:
        query = " ".join(query.split())
        if not 2 <= len(query) <= 120:
            return Discovery(notice="LOCG needs a title between 2 and 120 characters.")
        key = query.casefold()
        if cached_only:
            entry = self._current(key)
            if entry is None:
                return Discovery(notice="No cached LOCG results. Press Enter to search LOCG.")
            metrics.hits["locg"] += 1
            return self._result(entry, allow_counts=series_only)

        async with self._cache_turn():
            entry = self._current(key)
            if selected is not None and (
                entry is None or not any(row.id == selected for row in entry.items)
            ):
                return Discovery(notice="Search again before choosing a series for LOCG editions.")
            if entry is None:
                try:
                    entry = await self._series_entry(query)
                except (LocgPausedError, CatalogPreviewError) as exc:
                    return Discovery(notice=str(exc))
                except (OSError, ValueError, RuntimeError):
                    return Discovery(
                        notice="LOCG search is unavailable. Other sources are unaffected."
                    )
            else:
                metrics.hits["locg"] += 1
            if series_only:
                return self._result(entry, allow_counts=True)
            target = selected if selected is not None else entry.target(year)
            if target is not None and target not in entry.editions and target not in entry.failed:
                try:
                    saved = await self.store.editions(target) if self.store else None
                    if saved:
                        matches, ttl = saved
                        entry.expires = min(entry.expires, self._clock() + ttl)
                    else:
                        matches = await self._reader.publications("", target)
                    if matches.series_id != target:
                        raise ValueError("LOCG returned a different parent")
                    known = {r.id for p in entry.editions.values() for r in p.items}
                    if any(row.id in known for row in matches.items):
                        raise ValueError("LOCG publication appears under different series")
                    entry.editions[target] = matches
                    if not saved and self.store:
                        await self.store.save_editions(matches)
                except (LocgPausedError, LocgDeniedError, LocgProxyError) as exc:
                    # Keep the series and its Show editions action; no automatic retry.
                    result = self._result(entry, selected)
                    return Discovery(result.groups, f"{result.notice} {exc}".strip())
                except LocgResponseLimitError as exc:
                    entry.failed[target] = str(exc)
                except (OSError, ValueError, RuntimeError):
                    entry.failed[target] = (
                        "LOCG editions could not be verified. Series matches are still available."
                    )
            return self._result(entry, selected, allow_counts=True)

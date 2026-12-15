"""LOCG discovery and reviewed catalog selections. Search hits alone cannot be added."""

import asyncio
import hashlib
import json
import math
import re
import secrets
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import batched
from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from pullbox.core.issue_numbers import parse_issue_number_text

SEARCH_ROW_LIMIT = 200
CATALOG_ROW_LIMIT = 1000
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


class SeriesHit(_Row):
    publisher: _Text | None = None
    issue_count: int | None = Field(default=None, gt=0, le=10000, exclude=True)


class IssueDetails(BaseModel):
    """Optional publisher information for display, not evidence of a match."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    page_count: int | None = Field(default=None, gt=0, le=100000)
    release_date: str | None = None
    price: str | None = None


class Publication(_Row):
    variant_of: _Id | None = None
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
        if re.search(r"\bomnibus(?:\s+vol\.?\s+\d+)?(?:\s+(?:hc|hardcover|tpb?))?$", title):
            return "Omnibus"
        if re.search(r"\b(?:tpb?|trade paperback)$", title):
            return "Trade paperback"
        if re.search(r"\b(?:hc(?: premiere(?: hardcover)?)?|hardcover)$", title):
            return "Hardcover"
        return None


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
            if not 0 < len(self.items) < self.total:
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


@dataclass(frozen=True, slots=True)
class CatalogSelection:
    series: SeriesHit
    issues: tuple[CatalogIssue, ...]
    revision: str
    publication: Publication | None = None
    edition_ids: tuple[int, ...] = ()

    @property
    def title(self) -> str:
        return self.publication.title if self.publication else self.series.title

    @property
    def year(self) -> int | None:
        return self.publication.year if self.publication else self.series.year


@dataclass(slots=True)
class _Catalog:
    expires: float
    generation: str = field(default_factory=lambda: secrets.token_hex(16))
    pages: list[tuple[Publication, ...]] = field(default_factory=list)
    ids: set[int] = field(default_factory=set)
    variant_parents: set[int] = field(default_factory=set)
    more: bool = True
    lazy: bool = False
    total: int | None = None
    failure: str = ""
    reviewed_count: int | None = None
    details: dict[int, IssueDetails | None] = field(default_factory=dict)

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

    def selection(self, series: SeriesHit) -> CatalogSelection:
        # Lazy catalogs validate each raw page and its continuation flag. Never
        # infer a terminal page from the displayed (variant-filtered) row count.
        if (
            self.failure
            or not self.pages
            or not self.preview(series, len(self.pages)).ready_for_review
        ):
            raise CatalogPreviewError("LOCG could not verify the complete issue list.")
        bases = tuple(row for page in self.pages for row in page)
        if len(series.title) > 500 or len(series.publisher or "") > 255:
            raise CatalogPreviewError("The series or publisher name is too long to add.")
        issues = []
        seen: set[str] = set()
        for row in bases:
            if row.format_label:
                continue
            match = re.fullmatch(r"[^#]*#\s*([+-]?\d+(?:\.\d+)?(?:-?[a-zA-Z]+)?)", row.title)
            if not match:
                raise CatalogPreviewError(
                    "LOCG returned an unrecognized issue designation. No issues were added."
                )
            try:
                number, text = parse_issue_number_text(match[1])
            except ValueError as exc:
                raise CatalogPreviewError("LOCG returned an unsupported issue number.") from exc
            if text in seen:
                raise CatalogPreviewError(
                    f"LOCG lists more than one primary issue #{text}. No issues were added."
                )
            issues.append(CatalogIssue(row.id, number, text))
            seen.add(text)
        if not 1 <= len(issues) <= 10000:
            raise CatalogPreviewError("Select a series with 1 to 10,000 numbered issues.")
        self.reviewed_count = len(issues)
        revision = hashlib.sha256(
            json.dumps(
                [self.generation, series.model_dump(), [row.model_dump() for row in bases]],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return CatalogSelection(
            series,
            tuple(issues),
            revision,
            edition_ids=tuple(row.id for row in bases if row.format_label),
        )


class LocgReader(Protocol):
    """One grouped search or one query scoped to an explicitly identified parent."""

    async def series(self, query: str) -> SeriesPage: ...

    async def standard_series(self, query: str) -> SeriesPage: ...

    async def issue_details(self, series_id: int, row: Publication) -> IssueDetails | None: ...

    async def thumbnail(self, cover_id: int) -> bytes | None: ...

    def cached_thumbnail(self, cover_id: int) -> bytes | None: ...

    async def publications(self, query: str, series_id: int) -> PublicationPage: ...

    async def catalog(self, series_id: int, offset: int) -> CatalogPage: ...


class LocgPausedError(RuntimeError):
    """A temporary local limit or provider pause, never a rejected identity."""

    def __init__(self, seconds: float, *, hourly: bool = False):
        self.seconds = seconds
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


def _in_title(query: str, title: str) -> bool:
    def words(value: str) -> Counter[str]:
        return Counter(re.findall(r"\w+", value.casefold()))

    needle = words(query)
    return bool(needle) and needle <= words(title)


@dataclass(slots=True)
class _Entry:
    query: str
    page: SeriesPage
    expires: float
    editions: dict[int, PublicationPage] = field(default_factory=dict)
    failed: set[int] = field(default_factory=set)
    generation: str = field(default_factory=lambda: secrets.token_hex(16))
    counts: dict[int, int] | None = None

    def count_query(self) -> str:
        # A grouped count is the number matching the query, not necessarily the
        # series size. Never count an issue-number or issue-subtitle search.
        title = self.query.partition("#")[0].strip()
        if len(title) >= 2 and any(_in_title(title, s.title) for s in self.page.items):
            return title
        if len(self.page.items) == 1:
            title = self.page.items[0].title
            if 2 <= len(title) <= 120 and "#" not in title:
                return title
        return ""

    def target(self, year: int | None) -> int | None:
        """Expand at most one unambiguous parent. Never fan out a broad search."""
        if self.page.more:
            return None
        rows = [s for s in self.page.items if year is None or s.year == year]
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
        # Keep numbered annuals distinct; a standalone collected book contains
        # one library issue, not the issues collected within its covers.
        match = re.search(r"#\s*(\d+)$", row.title) if row.format_label == "Annual" else None
        try:
            number, text = parse_issue_number_text(match[1] if match else "1")
        except ValueError as exc:
            raise CatalogPreviewError("Unsupported annual number.") from exc
        revision = hashlib.sha256(
            json.dumps(
                [self.generation, series.model_dump(), row.model_dump()], sort_keys=True
            ).encode()
        ).hexdigest()
        return CatalogSelection(
            series, (CatalogIssue(row.id, number, text),), revision, publication=row
        )


class LocgDiscovery:
    """One instance per configured reader. No credentials, markup or ownership in cache."""

    def __init__(self, reader: LocgReader, *, clock: Callable[[], float] = time.monotonic):
        self._reader = reader
        self._clock = clock
        self._cache: OrderedDict[str, _Entry] = OrderedDict()
        self._catalogs: OrderedDict[int, _Catalog] = OrderedDict()
        self._lock = asyncio.Lock()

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
            for series in entry.page.items:
                if series.id == series_id:
                    if publication_id is not None:
                        return entry.edition(series, publication_id)
                    if current and self._clock() < current.expires:
                        return current.selection(series)
        raise CatalogPreviewError("The LOCG preview expired. Search again and review the issues.")

    def cached_cover(self, selection: CatalogSelection) -> bytes | None:
        """Do not substitute the parent artwork for an edition with no cover."""
        key = (selection.publication or selection.series).cover_id
        return self._reader.cached_thumbnail(key) if key else None

    async def thumbnail(self, cover_id: int) -> bytes | None:
        """Only recent series and standalone edition cards authorize a CDN read."""
        for entry in self._cache.values():
            if self._clock() >= entry.expires:
                continue
            if any(s.cover_id == cover_id for s in entry.page.items) or any(
                p.cover_id == cover_id and p.format_label
                for page in entry.editions.values()
                for p in page.items
            ):
                return await self._reader.thumbnail(cover_id)
        return None

    def _counts(self, entry: _Entry) -> dict[int, int]:
        counts = dict(entry.counts or {})
        for row in entry.page.items:
            catalog = self._catalogs.get(row.id)
            if catalog and catalog.expires > self._clock() and catalog.reviewed_count:
                counts[row.id] = catalog.reviewed_count
        return counts

    async def series_counts(self, ticket: str) -> dict[int, int]:
        """One optional, paced title lookup for the entire search, never one per card."""
        async with self._lock:
            entry = next((item for item in self._cache.values() if item.generation == ticket), None)
            if not entry or entry.expires <= self._clock():
                return {}
            query = entry.count_query()
            if entry.counts is None and query:
                entry.counts = {}
                try:
                    page = await self._reader.standard_series(query)
                except (OSError, ValueError, RuntimeError):
                    return self._counts(entry)
                by_id = {hit.id: hit for hit in page.items}
                for row in entry.page.items:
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
            for row in entry.page.items
            if selected is None or selected == row.id
        )
        notices = []
        if entry.page.more and selected is None:
            notices.append("LOCG returned more series. Narrow your search for additional matches.")
        elif len(groups) > 1 and not entry.editions and not entry.failed:
            notices.append(
                "For LOCG annuals and collections, narrow the title or add the series "
                "start year in parentheses."
            )
        if any(g.publications and g.publications.more for g in groups):
            notices.append("LOCG returned additional editions. Only the first page is shown.")
        if any(row.series.id in entry.failed for row in groups):
            notices.append(
                "LOCG editions could not be verified. Series matches are still available."
            )
        needs_counts = (
            allow_counts
            and entry.counts is None
            and not entry.failed
            and any(g.series.id not in counts for g in groups)
            and entry.count_query()
        )
        return Discovery(groups, " ".join(notices), entry.generation if needs_counts else "")

    async def catalog(self, query: str, series_id: int, page: int) -> CatalogPreview:
        """Read one requested page; only the server may advance the raw offset."""
        async with self._lock:
            entry = self._current(" ".join(query.split()).casefold())
            series = (
                next((row for row in entry.page.items if row.id == series_id), None)
                if entry
                else None
            )
            if series is None:
                raise CatalogPreviewError("Search again before previewing this series.")
            return await self._catalog_page(series, page)

    async def linked_catalog(self, parent: SeriesHit, page: int) -> int | None:
        """Check one page, skipping all cached display pages for this verified parent."""
        async with self._lock:
            await self._catalog_page(parent, page)
            current = self._catalogs[parent.id]
            return len(current.pages) + 1 if current.more else None

    def link_series(self, query: str, series_id: int) -> tuple[SeriesHit, str]:
        entry = self._current(" ".join(query.split()).casefold())
        if entry:
            for group in self._result(entry).groups:
                if group.series.id == series_id:
                    return group.series, entry.generation
        raise CatalogPreviewError("Search LOCG again before reviewing this series.")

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
        async with self._lock:
            hit, _ = self.link_issue(parent, number)
            if hit is None or str(hit.id) != expected_id:
                raise CatalogPreviewError("Browse LOCG again to review the exact numbered issue.")
            catalog = self._catalogs[parent.id]
            if not hit.slug:
                return None
            if hit.id not in catalog.details:
                try:
                    catalog.details[hit.id] = await self._reader.issue_details(parent.id, hit)
                except (OSError, ValueError, RuntimeError):
                    # A missing detail is not a failed match. Don't retry on every click.
                    catalog.details[hit.id] = None
            return catalog.details[hit.id]

    async def _catalog_page(self, series: SeriesHit, page: int) -> CatalogPreview:
        series_id = series.id
        current = self._catalogs.get(series_id)
        if current is None or self._clock() >= current.expires:
            if page != 1:
                raise CatalogPreviewError("Reopen the preview to start with the first page.")
            current = _Catalog(self._clock() + 1800)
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
                    chunk = await self._reader.catalog(series_id, len(current.ids))
                    current.append(chunk, series_id)
                except LocgPausedError:
                    raise
                except CatalogPreviewError as exc:
                    current.failure = str(exc)
                except (ValueError, RuntimeError, OSError):
                    current.failure = "LOCG could not verify this page. No issues were added."
            if current.failure:
                raise CatalogPreviewError(current.failure)
        return current.preview(series, page)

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
            return self._result(entry, allow_counts=series_only)

        async with self._lock:
            entry = self._current(key)
            if selected is not None and (
                entry is None or not any(row.id == selected for row in entry.page.items)
            ):
                return Discovery(notice="Search again before choosing a series for LOCG editions.")
            if entry is None:
                try:
                    page = await self._reader.series(query)
                except LocgPausedError as exc:
                    return Discovery(notice=str(exc))
                except (OSError, ValueError, RuntimeError):
                    return Discovery(
                        notice="LOCG search is unavailable. Other sources are unaffected."
                    )
                entry = _Entry(query, page, self._clock() + 1800)
                if len(self._cache) >= 32:
                    self._cache.popitem(last=False)
                self._cache[key] = entry
            if series_only:
                return self._result(entry, allow_counts=True)
            target = selected if selected is not None else entry.target(year)
            if target is not None and target not in entry.editions and target not in entry.failed:
                try:
                    matches = await self._reader.publications("", target)
                    if matches.series_id != target:
                        raise ValueError("LOCG returned a different parent")
                    known = {r.id for p in entry.editions.values() for r in p.items}
                    if any(row.id in known for row in matches.items):
                        raise ValueError("LOCG publication appears under different series")
                    entry.editions[target] = matches
                except LocgPausedError as exc:
                    # Keep the series and its Show editions action; no automatic retry.
                    result = self._result(entry, selected)
                    return Discovery(result.groups, f"{result.notice} {exc}".strip())
                except (OSError, ValueError, RuntimeError):
                    entry.failed.add(target)
            return self._result(entry, selected, allow_counts=True)

"""Database-backed search target loaders and batch target execution."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Select, and_, exists, func, or_, select

from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.issue_title import collection_title_number
from pullbox.core.languages import language_code
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.publication import PUBLICATION_FIELDS, comicvine_label, normalize
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.release_year_matching import ReleaseYearContext
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.library import LibraryFile
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.schemas.publication import PublicationRead
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.services.publisher_registry import publisher_names

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.indexer import IndexerConfig
    from pullbox.providers.base import ReleaseResult
    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.direct_search_coordinator import DirectSearchOutcome
    from pullbox.services.release_validator import ValidationResult
    from pullbox.services.search_types import IssueSearchMode, SearchEvalKwargs, ValidatorKwargs


@dataclass(frozen=True)
class IssueSearchTarget:
    """Read-only issue + series search context."""

    issue_id: int
    series_id: int
    series_title: str
    issue_number: float
    issue_type: IssueType
    issue_number_text: str | None = None
    issue_title: str | None = None
    series_year: int | None = None
    release_year: int | None = None
    alternate_names: list[str] | None = None
    series_issue_count: int | None = None
    store_year: int | None = None
    series_continuing: bool = False
    # Supplemental evidence never changes the canonical tracking or acquisition identity.
    publication: PublicationRead = field(default_factory=PublicationRead)
    publication_year: int | None = None
    alternative_number: str | None = None
    publisher: str | None = None
    publisher_names: PublisherNames = field(default_factory=PublisherNames, repr=False)
    language: str | None = None
    verified_alternative: bool = False
    isbn: str | None = None
    upc: str | None = None

    @property
    def discovery_type(self) -> IssueType:
        """A provider's single type hint is not an acquisition or ownership decision."""
        p = self.publication
        if "issue_designation" not in p.conflicts and p.issue_designation in {"annual", "special"}:
            return IssueType(p.issue_designation)
        for edition, kind in (
            ("omnibus", IssueType.OMNIBUS),
            ("compendium", IssueType.COMPENDIUM),
            ("original_graphic_novel", IssueType.OGN),
            ("deluxe", IssueType.DELUXE),
        ):
            if edition in p.edition_types:
                return kind
        if p.publication_type == "graphic_novel" and "publication_type" not in p.conflicts:
            return IssueType.GN
        if "binding" not in p.conflicts:
            if p.binding == "hardcover":
                return IssueType.HC
            if p.binding == "trade_paperback":
                return IssueType.TPB
        if (
            p.publication_type == "collected_edition"
            and "publication_type" not in p.conflicts
            and self.issue_type == IssueType.ISSUE
        ):
            return IssueType.VOLUME
        if p.publishing_format == "one_shot" and "publishing_format" not in p.conflicts:
            return IssueType.ONE_SHOT
        return self.issue_type

    @property
    def discovery_volume(self) -> str | None:
        p = self.publication
        if p.volume_number and not {"volume_number", "volume_designation"}.intersection(
            p.conflicts
        ):
            return str(p.volume_number)
        # A leading "Book One" is a useful search hint even on an old regular issue.
        # Never interpret a story's "Part 2" as a second book.
        if "volume_number" not in p.sources and "volume_number" not in p.conflicts:
            label = comicvine_label(self.issue_title)
            if label and (number := normalize(title=label).volume_number):
                return str(number)
            if issue_type_family(self.discovery_type) == TypeFamily.COLLECTION:
                return collection_title_number(self.issue_title) or self.effective_issue_number_text
        if issue_type_family(self.discovery_type) == TypeFamily.COLLECTION:
            return self.effective_issue_number_text
        return None

    @property
    def discovery_series_year(self) -> int | None:
        return _provider_year(self.series_year)

    @property
    def discovery_release_year(self) -> int | None:
        return (
            _provider_year(self.release_year)
            or _provider_year(self.store_year)
            or _provider_year(self.publication_year)
        )

    @property
    def discovery_year(self) -> int | None:
        if self.discovery_volume or self.discovery_type == IssueType.ONE_SHOT:
            return self.discovery_release_year or self.discovery_series_year
        return self.discovery_series_year or self.discovery_release_year

    @property
    def discovery_years(self) -> tuple[int, ...]:
        return tuple(
            dict.fromkeys(
                year
                for year in (
                    self.discovery_year,
                    self.discovery_series_year,
                    _provider_year(self.publication_year),
                    _provider_year(self.store_year),
                )
                if year is not None
            )
        )

    @property
    def search_aliases(self) -> tuple[str, ...]:
        """Only saved matching aliases, not localized publication titles."""
        names = {self.series_title.casefold()}
        result = []
        for alias in self.alternate_names or ():
            alias = alias.strip()
            if (
                alias
                and alias.isprintable()
                and len(alias) <= 500
                and alias.casefold() not in names
            ):
                names.add(alias.casefold())
                result.append(alias)
                if len(result) == 25:
                    break
        return tuple(result)

    @property
    def year_context(self) -> ReleaseYearContext:
        """Use existing catalog dates for confidence, not extra provider lookups."""
        return ReleaseYearContext(
            series_year=self.series_year,
            publication_years=tuple(
                sorted({year for year in (self.release_year, self.store_year) if year is not None})
            ),
            series_continuing=self.series_continuing,
        )

    @property
    def matching_year_context(self) -> ReleaseYearContext:
        """Restrict matching to known publication dates; never use placeholder years."""
        return ReleaseYearContext(
            series_year=self.discovery_series_year,
            publication_years=tuple(
                sorted(
                    {
                        y
                        for y in (self.release_year, self.store_year, self.publication_year)
                        if y is not None and _provider_year(y)
                    }
                )
            ),
            series_continuing=self.series_continuing,
        )

    @property
    def search_year(self) -> int | None:
        """Use publication year for collections and series year for serial issues."""
        if issue_type_family(self.issue_type) is TypeFamily.COLLECTION:
            return self.release_year or self.series_year
        return self.series_year

    @property
    def effective_issue_number_text(self) -> str:
        """Return the canonical search identity with legacy numeric fallback."""
        return self.issue_number_text or format_issue_number(self.issue_number)


@dataclass(frozen=True)
class IssueSearchOutcome:
    """Fully evaluated result of searching for one issue target."""

    target: IssueSearchTarget
    mode: IssueSearchMode
    query_count: int
    raw_results: list[ReleaseResult]
    filtered_results: list[ReleaseResult]
    matched: list[ValidationResult]
    rejected: list[ValidationResult]
    best_release: ReleaseResult | None
    best_validation: ValidationResult | None
    search_details: dict[str, object]
    elapsed_ms: int
    used_fallback: bool = False
    direct_outcome: DirectSearchOutcome | None = None
    dc_outcome: DcSearchOutcome | None = None

    @property
    def results_found_count(self) -> int:
        """Count discovered candidates, independently of acquisition success."""
        return len(self.raw_results) + sum(
            len(outcome.matched) + len(outcome.rejected)
            for outcome in (self.direct_outcome, self.dc_outcome)
            if outcome is not None
        )

    @property
    def results_rejected_count(self) -> int:
        """Only validation rejections count, not unused or unavailable matches."""
        return len(self.rejected) + sum(
            len(outcome.rejected)
            for outcome in (self.direct_outcome, self.dc_outcome)
            if outcome is not None
        )


SearchOutcomeCallback = Callable[[IssueSearchOutcome], Awaitable[None]]


def arc_issue_release_filter(*, today: date | None = None) -> Any:
    """Track upcoming members now, but search on/after their publication date.

    Store date takes precedence over Comic Vine's later cover date. Undated
    issues remain eligible; a legacy upcoming flag never bypasses this rule.
    """
    publication_date = func.coalesce(Issue.store_date, Issue.release_date)
    return or_(publication_date.is_(None), publication_date <= (today or date.today()))


def wanted_issue_eligibility_filter(*, today: date | None = None) -> Any:
    """Return the shared series-or-story-arc wanted-search eligibility filter.

    Story arcs only widen the existing target gate. A resolved arc member may
    retain the canonical series-owned SKIPPED state, but it still enters the
    normal wanted-search runner, so provider cooldowns, result selection,
    pending intervention suppression, and duplicate acquisition remain shared.
    """
    monitored_story_arc = exists().where(
        and_(
            IssueStoryArc.issue_id == Issue.id,
            IssueStoryArc.story_arc_id == StoryArc.id,
            IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
            StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
            StoryArc.monitored.is_(True),
        )
    )
    return and_(
        Issue.manual_skip.is_(False),
        or_(
            and_(
                Issue.status == IssueStatus.WANTED,
                Series.monitored.is_(True),
            ),
            and_(
                arc_issue_acquisition_filter(today=today),
                monitored_story_arc,
            ),
        ),
    )


def arc_issue_acquisition_filter(*, today: date | None = None) -> Any:
    """One missing-issue contract for manual and scheduled arc searches."""
    active_download = exists().where(
        DownloadHistory.issue_id == Issue.id,
        or_(
            DownloadHistory.state.in_(
                (
                    DownloadState.QUEUED,
                    DownloadState.SENT,
                    DownloadState.DOWNLOADING,
                    DownloadState.FINALIZING,
                    DownloadState.PAUSED,
                    DownloadState.RETRY_PENDING,
                    DownloadState.POST_PROCESSING,
                )
            ),
            and_(
                DownloadHistory.state == DownloadState.COMPLETED,
                DownloadHistory.imported_at.is_(None),
            ),
        ),
    )
    return and_(
        arc_issue_release_filter(today=today),
        Issue.status.in_((IssueStatus.WANTED, IssueStatus.SKIPPED)),
        Issue.manual_skip.is_(False),
        ~exists().where(LibraryFile.issue_id == Issue.id),
        ~active_download,
        ~exists().where(
            PendingMatch.issue_id == Issue.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
        ),
    )


class SearchIssueTargetFunc(Protocol):
    """Callable shape for searching a single issue target."""

    def __call__(
        self,
        session: AsyncSession,
        target: IssueSearchTarget,
        *,
        mode: IssueSearchMode = "deep",
        indexer_configs: dict[int, IndexerConfig] | None = None,
        eval_kwargs: SearchEvalKwargs | None = None,
        validator_kwargs: ValidatorKwargs | None = None,
        source_priority: list[str] | None = None,
        auto_fallback: bool = False,
        force_generic: bool = False,
        session_lock: asyncio.Lock | None = None,
    ) -> Awaitable[IssueSearchOutcome]: ...


def _provider_year(year: int | None) -> int | None:
    """The direct search contract excludes placeholders such as 9999."""
    return year if year is not None and 1800 <= year <= 2200 else None


def search_target_statement() -> Select[*tuple[Any, ...]]:
    """The same library projection for interactive, series, Wanted and arc searches."""
    return (
        select(
            Issue.id.label("issue_id"),
            Issue.series_id.label("series_id"),
            Issue.issue_number.label("issue_number"),
            Issue.issue_number_text.label("issue_number_text"),
            Issue.issue_type.label("issue_type"),
            Issue.title.label("issue_title"),
            Issue.release_date.label("release_date"),
            Issue.store_date.label("store_date"),
            Issue.alternative_number,
            Issue.legacy_number,
            Issue.publication_date_iso,
            Issue.publication_date_precision,
            Issue.publication_date_uncertain,
            Series.series_type,
            Series.binding,
            Series.language,
            Publisher.name.label("publisher"),
            Series.title.label("series_title"),
            Series.year_start.label("series_year"),
            Series.alternate_names.label("alternate_names"),
            Series.issue_count.label("series_issue_count"),
            Series.status.label("series_status"),
            Series.status_override.label("status_override"),
        )
        .join(Series, Series.id == Issue.series_id)
        .outerjoin(Publisher, Publisher.id == Series.publisher_id)
    )


def _number_key(value: str | None) -> str | None:
    if not value or not re.fullmatch(
        r"[0-9]{1,9}(?:\.[0-9]{1,6})?(?:-?[A-Za-z]{1,8})?", value.strip()
    ):
        return None
    return normalize_issue_number_text(value)


async def _number_owners(
    session: AsyncSession, series: set[int]
) -> dict[tuple[int, str], set[int]]:
    """A sibling's primary or alternate number must not become our alias."""
    if not series:
        return {}
    rows = await session.execute(
        select(
            Issue.series_id,
            Issue.id,
            Issue.issue_number,
            Issue.issue_number_text,
            Issue.alternative_number,
            Issue.legacy_number,
        ).where(Issue.series_id.in_(series))
    )
    owners: dict[tuple[int, str], set[int]] = {}
    for sid, iid, number, text, alternative, legacy in rows:
        for value in (text or format_issue_number(number), alternative, legacy):
            if key := _number_key(value):
                owners.setdefault((sid, key), set()).add(iid)
    return owners


async def search_targets_from_rows(
    session: AsyncSession, rows: Sequence[Any]
) -> list[IssueSearchTarget]:
    result: list[IssueSearchTarget] = []
    aliases = await publisher_names(session) if rows else PublisherNames()
    for start in range(0, len(rows), 100):
        page = rows[start : start + 100]
        ids = {r.issue_id for r in page}
        baselines = await load_metadata_baselines(session, MetadataEntityKind.ISSUE, ids)
        owners = await _number_owners(session, {r.series_id for r in page if r.alternative_number})
        codes: dict[int, dict[str, str]] = {}
        for iid, scheme, literal in await session.execute(
            select(
                IssueEdition.issue_id, IssueEditionIdentifier.scheme, IssueEditionIdentifier.literal
            )
            .join(IssueEditionIdentifier)
            .where(
                IssueEdition.issue_id.in_(ids),
                IssueEdition.edition_key == "library",
                IssueEditionIdentifier.scheme.in_(("isbn", "upc")),
            )
        ):
            code = exact_cover_code(literal) if scheme == "upc" else barcode_gtin("isbn", literal)
            if code:
                codes.setdefault(iid, {})[scheme] = code
        facts = await classifications(
            session,
            [
                PublicationTarget(r.series_id, r.series_type, r.binding, r.issue_id, r.issue_type)
                for r in page
            ],
            editor=True,
            issue_values=baselines,
        )
        for r, f in zip(page, facts, strict=True):
            saved = baselines.get(r.issue_id)
            key = _number_key(r.alternative_number)
            verified = False
            if saved:
                origins = saved.snapshot.origins
                overrides = {
                    PUBLICATION_FIELDS[o.field]
                    for o in origins
                    if o.field in PUBLICATION_FIELDS and (o.user_override or not o.managed_source)
                }
                if overrides.intersection(f.conflicts):
                    f = f.model_copy(
                        update={"conflicts": tuple(k for k in f.conflicts if k not in overrides)}
                    )
                verified = bool(
                    key
                    and owners.get((r.series_id, key)) == {r.issue_id}
                    and saved.snapshot.values.alternative_number == r.alternative_number
                    and any(
                        o.field == "alternative_number"
                        and (
                            o.user_override
                            or o.managed_source
                            or isinstance(o.copied_from, MetadataSource)
                            or o.copied_from == "locg"
                        )
                        for o in origins
                    )
                )
            result.append(_target_from_row(r, f, verified, codes.get(r.issue_id, {}), aliases))
    return result


def _target_from_row(
    row: Any,
    publication: PublicationRead,
    verified: bool,
    codes: dict[str, str],
    aliases: PublisherNames,
) -> IssueSearchTarget:
    """Build a search target from a SQLAlchemy row with the expected labels."""
    release_date = getattr(row, "release_date", None) or getattr(row, "store_date", None)
    series_issue_count = getattr(row, "series_issue_count", None)
    store_date = getattr(row, "store_date", None)
    lifecycle = getattr(row, "status_override", None) or getattr(row, "series_status", None)
    printed = row.publication_date_iso
    year = None
    if (
        printed
        and not row.publication_date_uncertain
        and row.publication_date_precision in {"day", "month", "year"}
        and re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", printed)
    ):
        year = _provider_year(int(printed[:4]))
    alternative = row.alternative_number
    if row.legacy_number and row.legacy_number != alternative:
        alternative = None
    return IssueSearchTarget(
        issue_id=int(row.issue_id),
        series_id=int(row.series_id),
        series_title=str(row.series_title),
        issue_number=float(row.issue_number),
        issue_type=IssueType(str(row.issue_type)) if row.issue_type else IssueType.ISSUE,
        issue_number_text=(
            str(row.issue_number_text) if getattr(row, "issue_number_text", None) else None
        ),
        issue_title=str(row.issue_title) if row.issue_title else None,
        series_year=int(row.series_year) if row.series_year else None,
        release_year=release_date.year if release_date is not None else None,
        store_year=store_date.year if store_date is not None else None,
        series_continuing=str(lifecycle).casefold() == "continuing",
        publication=publication,
        publication_year=year,
        alternative_number=alternative,
        verified_alternative=verified and bool(alternative),
        isbn=codes.get("isbn"),
        upc=codes.get("upc"),
        publisher=row.publisher,
        publisher_names=aliases,
        language=language_code(row.language),
        alternate_names=list(row.alternate_names) if row.alternate_names else None,
        series_issue_count=(int(series_issue_count) if series_issue_count is not None else None),
    )


async def load_issue_search_target(
    session: AsyncSession,
    issue_id: int,
) -> IssueSearchTarget | None:
    """Load one issue search target."""
    result = await session.execute(search_target_statement().where(Issue.id == issue_id).limit(1))
    row = result.first()
    if row is None:
        return None
    return (await search_targets_from_rows(session, [row]))[0]


async def load_series_wanted_search_targets(
    session: AsyncSession,
    series_id: int,
) -> list[IssueSearchTarget]:
    """Load all wanted issue targets for one series."""
    result = await session.execute(
        search_target_statement()
        .where(Issue.series_id == series_id)
        .where(Issue.status == IssueStatus.WANTED)
        .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
    )
    return await search_targets_from_rows(session, result.all())


async def search_issue_targets(
    session: AsyncSession,
    targets: list[IssueSearchTarget],
    *,
    mode: IssueSearchMode,
    search_issue_target_func: SearchIssueTargetFunc,
    indexer_configs: dict[int, IndexerConfig] | None = None,
    eval_kwargs: SearchEvalKwargs | None = None,
    validator_kwargs: ValidatorKwargs | None = None,
    source_priority: list[str] | None = None,
    auto_fallback: bool = False,
    force_generic: bool = False,
    concurrency: int = 5,
    on_outcome: SearchOutcomeCallback | None = None,
) -> list[IssueSearchOutcome]:
    """Search issue targets with bounded concurrency."""
    if not targets:
        return []

    semaphore = asyncio.Semaphore(min(concurrency, len(targets)) or 1)
    # Provider requests stay concurrent, but every AsyncSession operation is serialized.
    session_lock = asyncio.Lock()

    async def _search(target: IssueSearchTarget) -> IssueSearchOutcome:
        async with semaphore:
            outcome = await search_issue_target_func(
                session,
                target,
                mode=mode,
                indexer_configs=indexer_configs,
                eval_kwargs=eval_kwargs,
                validator_kwargs=validator_kwargs,
                source_priority=source_priority,
                auto_fallback=auto_fallback,
                force_generic=force_generic,
                session_lock=session_lock,
            )
        if on_outcome is not None:
            async with session_lock:
                await on_outcome(outcome)
        return outcome

    return await asyncio.gather(*[_search(target) for target in targets])


async def load_wanted_issue_search_targets(
    session: AsyncSession,
    *,
    limit: int = 50,
    after: tuple[int, float, int] | None = None,
) -> list[IssueSearchTarget]:
    """Load wanted issue targets for the global sweep."""
    filters = [
        wanted_issue_eligibility_filter(),
        ~exists().where(
            and_(
                PendingMatch.issue_id == Issue.id,
                PendingMatch.status == PendingMatchStatus.PENDING,
            )
        ),
    ]
    if after is not None:
        series_id, issue_number, issue_id = after
        filters.append(
            or_(
                Issue.series_id > series_id,
                and_(Issue.series_id == series_id, Issue.issue_number > issue_number),
                and_(
                    Issue.series_id == series_id,
                    Issue.issue_number == issue_number,
                    Issue.id > issue_id,
                ),
            )
        )

    result = await session.execute(
        search_target_statement()
        .where(*filters)
        .order_by(Issue.series_id, Issue.issue_number, Issue.id)
        .limit(limit)
    )
    return await search_targets_from_rows(session, result.all())


async def load_wanted_issue_search_targets_by_ids(
    session: AsyncSession,
    issue_ids: list[int],
) -> list[IssueSearchTarget]:
    """Load still-eligible wanted targets while preserving snapshot order."""
    if not issue_ids:
        return []
    result = await session.execute(
        search_target_statement().where(
            Issue.id.in_(issue_ids),
            wanted_issue_eligibility_filter(),
            ~exists().where(
                and_(
                    PendingMatch.issue_id == Issue.id,
                    PendingMatch.status == PendingMatchStatus.PENDING,
                )
            ),
        )
    )
    targets_by_id = {
        target.issue_id: target for target in await search_targets_from_rows(session, result.all())
    }
    return [targets_by_id[issue_id] for issue_id in issue_ids if issue_id in targets_by_id]

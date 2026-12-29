"""Database-backed search target loaders and batch target execution."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Select, and_, exists, func, or_, select

from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.issue_title import collection_title_number
from pullbox.core.languages import language_code
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.publication import PUBLICATION_FIELDS, comicvine_label, normalize
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.release_year_matching import ReleaseYearContext
from pullbox.core.timezone import get_timezone
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series, SeriesType
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.schemas.publication import PublicationRead
from pullbox.services.catalog.contract import CatalogError
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.issue_acquisition import active_issue_download as active_issue_download
from pullbox.services.issue_acquisition import available_for_monitoring, pending_review
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.services.publisher_registry import publisher_names
from pullbox.services.search_issue_hints import verified_terms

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
    multiple_series_runs: bool = False
    verified_search_terms: tuple[str, ...] = ()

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
            if edition in p.edition_types and "edition_types" not in p.conflicts:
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
        if self.issue_number_text and re.search(
            r"[/\u2212\u00bc-\u00be]|^\.", self.issue_number_text
        ):
            try:
                return normalize_issue_number_text(self.issue_number_text)
            except ValueError:
                pass
        return self.issue_number_text or format_issue_number(self.issue_number)

    @property
    def uses_number_hints(self) -> bool:
        return (
            self.discovery_type == IssueType.ISSUE
            and (self.issue_number < 0 or self.issue_number % 1 != 0)
            and self.effective_issue_number_text == format_issue_number(self.issue_number)
        )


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


def automatic_search_release_filter(*, today: date | None = None) -> Any:
    """Open automatic searches two calendar days before release in the app timezone.

    Store date takes precedence over Comic Vine's later cover date. Undated
    issues remain eligible; a legacy upcoming flag never bypasses this rule.
    """
    publication_date = func.coalesce(Issue.store_date, Issue.release_date)
    through = (today or datetime.now(get_timezone()).date()) + timedelta(days=2)
    return or_(publication_date.is_(None), publication_date <= through)


def wanted_issue_eligibility_filter(
    *,
    today: date | None = None,
    manual: bool = False,
    search_log_id: int | None = None,
    series_only: bool = False,
) -> Any:
    """Return the shared series-or-story-arc wanted-search eligibility filter.

    Story arcs only widen the existing target gate. A resolved arc member may
    retain the canonical series-owned SKIPPED state, but it still enters the
    normal wanted-search runner, so provider cooldowns, result selection,
    pending intervention suppression, and duplicate acquisition remain shared.
    """
    series = and_(Issue.status == IssueStatus.WANTED, Series.monitored.is_(True))
    return and_(
        missing_issue_filter(today=today, manual=manual, search_log_id=search_log_id),
        series if series_only else or_(series, monitored_arc_member()),
    )


def monitored_arc_chapter() -> Any:
    """Only active, monitored arcs with a confirmed library issue contribute gaps."""
    return and_(
        IssueStoryArc.story_arc_id == StoryArc.id,
        IssueStoryArc.resolution_state == StoryArcResolutionState.RESOLVED,
        StoryArc.lifecycle == StoryArcLifecycle.ACTIVE,
        StoryArc.monitored.is_(True),
    )


def monitored_arc_member() -> Any:
    """A resolved monitored chapter remains independent of the series toggle."""
    return (
        exists().where(IssueStoryArc.issue_id == Issue.id, monitored_arc_chapter()).correlate(Issue)
    )


def missing_issue_filter(
    *, today: date | None = None, manual: bool = False, search_log_id: int | None = None
) -> Any:
    """Manual bulk searches bypass only the date, never acquisition safeguards."""
    return and_(
        manual or automatic_search_release_filter(today=today),
        Issue.status.in_((IssueStatus.WANTED, IssueStatus.SKIPPED)),
        available_for_monitoring(search_log_id=search_log_id),
        ~pending_review(search_log_id=search_log_id),
    )


async def wanted_target_still_eligible(
    session: AsyncSession,
    target: IssueSearchTarget,
    *,
    search_log_id: int,
    manual: bool,
    series_only: bool,
) -> bool:
    """Search results may return after a pause, import or new acquisition."""
    return (
        await session.scalar(
            select(Issue.id)
            .join(Series, Series.id == Issue.series_id)
            .where(
                Issue.id == target.issue_id,
                Issue.series_id == target.series_id,
                wanted_issue_eligibility_filter(
                    manual=manual,
                    search_log_id=search_log_id,
                    series_only=series_only,
                ),
            )
        )
        is not None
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


async def _ambiguous_issue_ids(session: AsyncSession, rows: Sequence[Any]) -> set[int]:
    """Find the same regular issue in another run, including unmonitored series.

    Compare normalized names once per series, then check issue numbers only
    on overlapping runs. Never fetch the complete issue catalog per target.
    """
    names: dict[str, set[int]] = {}
    targets: dict[int, dict[str, int]] = {}
    years: dict[int, int] = {}
    for row in rows:
        if row.issue_type != IssueType.ISSUE or not _provider_year(row.series_year):
            continue
        sid = row.series_id
        if sid not in targets:
            years[sid] = row.series_year
            for title in (row.series_title, *(row.alternate_names or [])):
                if name := NameMatcher.normalize(title):
                    names.setdefault(name, set()).add(sid)
        # Issue.issue_number_text is canonical and preserves suffixes such as 10A.
        number = row.issue_number_text or format_issue_number(row.issue_number)
        targets.setdefault(sid, {})[number] = row.issue_id
    if not targets:
        return set()

    peers: dict[int, set[int]] = {}
    catalog = await session.execute(
        select(Series.id, Series.title, Series.alternate_names, Series.year_start).where(
            Series.series_type == SeriesType.STANDARD, Series.year_start.between(1800, 2200)
        )
    )
    for sid, title, aliases, year in catalog:
        for label in (title, *(aliases or [])):
            for wanted in names.get(NameMatcher.normalize(label), set()):
                if wanted != sid and years[wanted] != year:
                    peers.setdefault(sid, set()).add(wanted)

    ambiguous: set[int] = set()
    series_ids = list(peers)
    for start in range(0, len(series_ids), 500):
        issues = await session.execute(
            select(Issue.series_id, Issue.issue_number_text, Issue.issue_number).where(
                Issue.series_id.in_(series_ids[start : start + 500]),
                Issue.issue_type == IssueType.ISSUE,
            )
        )
        for sid, text, numeric in issues:
            key = text or format_issue_number(numeric)
            for wanted in peers[sid]:
                if key in targets[wanted]:
                    ambiguous.add(targets[wanted][key])
    return ambiguous


def _missing_edition(target: IssueSearchTarget) -> bool:
    p = target.publication
    return (
        target.issue_type in {IssueType.HC, IssueType.TPB, IssueType.VOLUME}
        and bool(target.series_year)
        and not p.edition_types
        and "edition_types" not in p.sources
        and not {"publication_type", "issue_designation", "edition_types", "binding"}.intersection(
            p.conflicts
        )
        and not p.issue_designation
        and (
            p.publication_type in (None, "collected_edition")
            or p.sources.get("publication_type") == "legacy"
        )
        and len(normalize(title=target.series_title).edition_types) == 1
    )


def _with_catalog_edition(
    target: IssueSearchTarget, title: str, year: int | None
) -> IssueSearchTarget:
    """Supplement a verified legacy link, never classify from the release or binding alone."""
    if (
        not _missing_edition(target)
        or target.series_year != year
        or title.strip().casefold() != target.series_title.strip().casefold()
    ):
        return target
    editions = normalize(title=title).edition_types
    if len(editions) != 1 or editions[0] not in {
        "omnibus",
        "compendium",
        "original_graphic_novel",
        "deluxe",
    }:
        return target
    p = target.publication
    return replace(
        target,
        publication=p.model_copy(
            update={
                "edition_types": editions,
                "sources": {**p.sources, "edition_types": MetadataSource.COMICVINE_LOCAL.value},
                "inherited": (*p.inherited, "edition_types"),
            }
        ),
    )


async def _catalog_editions(session: AsyncSession, targets: list[IssueSearchTarget]) -> None:
    """Batch exact volume IDs for older links without a saved publication observation."""
    ids = {t.series_id for t in targets if _missing_edition(t)}
    if not ids:
        return
    rows = await session.execute(
        select(SeriesExternalIdentity.series_id, SeriesExternalIdentity.external_id).where(
            SeriesExternalIdentity.series_id.in_(ids),
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.COMICVINE,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    links = {sid: int(cv) for sid, cv in rows if re.fullmatch(r"[1-9][0-9]{0,17}", cv)}
    if not links or not any(
        p.source == MetadataSource.COMICVINE_LOCAL and p.enabled and not p.configuration_status
        for p in await read_source_policies(session)
    ):
        return
    reader = get_catalog_reader()
    try:
        if not reader.available:
            return
        catalog = await reader.series_publishers(list(links.values()))
    except CatalogError:
        return
    for index, target in enumerate(targets):
        if row := catalog.get(links.get(target.series_id, 0)):
            targets[index] = _with_catalog_edition(target, row.title, row.year)


async def search_targets_from_rows(
    session: AsyncSession, rows: Sequence[Any]
) -> list[IssueSearchTarget]:
    result: list[IssueSearchTarget] = []
    aliases = await publisher_names(session) if rows else PublisherNames()
    ambiguous = await _ambiguous_issue_ids(session, rows)
    for start in range(0, len(rows), 100):
        page = rows[start : start + 100]
        page_targets: list[IssueSearchTarget] = []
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
            page_targets.append(
                _target_from_row(
                    r, f, verified, codes.get(r.issue_id, {}), aliases, r.issue_id in ambiguous
                )
            )
        await _catalog_editions(session, page_targets)
        unusual = {
            t.issue_id: t.effective_issue_number_text for t in page_targets if t.uses_number_hints
        }
        if unusual:
            hints = await verified_terms(session, unusual)
            for index, target in enumerate(page_targets):
                if terms := hints.get(target.issue_id):
                    page_targets[index] = replace(target, verified_search_terms=terms)
        result.extend(page_targets)
    return result


def _target_from_row(
    row: Any,
    publication: PublicationRead,
    verified: bool,
    codes: dict[str, str],
    aliases: PublisherNames,
    multiple_series_runs: bool = False,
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
        multiple_series_runs=multiple_series_runs,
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
    *,
    manual: bool = False,
    replacement_issue_id: int | None = None,
) -> list[IssueSearchTarget]:
    """Load wanted issues, optionally restricted to one quarantined copy."""
    statement = (
        search_target_statement()
        .where(Issue.series_id == series_id)
        .where(wanted_issue_eligibility_filter(manual=manual, series_only=True))
        .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
    )
    if replacement_issue_id is not None:
        statement = statement.where(Issue.id == replacement_issue_id)
    result = await session.execute(statement)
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
    filters = [wanted_issue_eligibility_filter()]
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
    *,
    manual: bool = False,
) -> list[IssueSearchTarget]:
    """Load still-eligible wanted targets while preserving snapshot order."""
    if not issue_ids:
        return []
    result = await session.execute(
        search_target_statement().where(
            Issue.id.in_(issue_ids),
            wanted_issue_eligibility_filter(manual=manual),
        )
    )
    targets_by_id = {
        target.issue_id: target for target in await search_targets_from_rows(session, result.all())
    }
    return [targets_by_id[issue_id] for issue_id in issue_ids if issue_id in targets_by_id]

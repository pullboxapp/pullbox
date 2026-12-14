"""Preview missing library values from exact local catalog links, never files."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue
from pullbox.schemas.metadata_snapshot import ContentRating
from pullbox.schemas.metadata_sources import ProviderIssueRead, SourceStatus
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_refresh_snapshot import fetch_metadata_snapshot
from pullbox.services.metadata_series_refresh_state import (
    RefreshEntityState,
    read_series_refresh_state,
)
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.series_metadata_links import SOURCE_LABELS

PAGE_SIZE = 25
_LOCAL = frozenset({MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL})
_SERIES = {
    "sort_title": "Sort title",
    "description": "Description",
    "publisher": "Publisher",
    "year_start": "Start year",
    "year_end": "End year",
    "volume": "Volume",
    "language": "Language",
}
_ISSUE = {
    "title": "Title",
    "description": "Summary",
    "cover_date": "Cover date",
    "store_date": "Store date",
    "page_count": "Catalog page count",
    "credits": "Creator credits",
    "content_rating": "Content rating",
}


@dataclass(frozen=True)
class Proposal:
    field: str
    value: str
    source: str


@dataclass(frozen=True)
class RecordPreview:
    label: str
    proposals: tuple[Proposal, ...] = ()
    notice: str = ""


@dataclass(frozen=True)
class EnrichmentPreview:
    title: str
    year: int | None
    issue_count: int
    records: tuple[RecordPreview, ...]

    @property
    def proposal_count(self) -> int:
        return sum(len(record.proposals) for record in self.records)


def _display(value: object) -> str:
    if isinstance(value, ContentRating):
        return value.label
    if isinstance(value, tuple):
        return "; ".join(f"{c.name} ({c.role})" if c.role else c.name for c in value)
    return str(value)


async def _preview_record(
    reader: MetadataSourceRegistry,
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    *,
    only_issue: bool,
) -> RecordPreview:
    number = record.values.issue_number_text
    label = f"#{number}" if parent else "Series"
    fields = _ISSUE if parent else _SERIES
    # An origin on a blank field can represent a deliberate clear even when unlocked.
    reserved = {o.field for o in record.baseline.origins} if record.baseline else set()
    missing = frozenset(
        key
        for key in fields
        if key not in reserved
        and key not in record.overrides
        and missing_metadata_value(getattr(record.values, key))
        and (not record.baseline or missing_metadata_value(getattr(record.baseline.values, key)))
    )
    if not missing:
        return RecordPreview(label, notice="No eligible gaps.")
    links = {ref.namespace for ref in record.identities}
    if parent:
        links.intersection_update(ref.namespace for ref in parent.identities)
    if not links:
        return RecordPreview(
            label,
            notice="No verified provider link."
            if not parent
            else "No verified issue and series link from the same provider.",
        )
    if not any(source.identity_namespace in links for source in _LOCAL):
        return RecordPreview(
            label, notice="No local catalog link. Online providers were not queried."
        )
    try:
        fetched = await fetch_metadata_snapshot(
            reader,
            MetadataEntityKind.ISSUE if parent else MetadataEntityKind.SERIES,
            record.identities,
            now=datetime.now(UTC),
            requested_fields=missing,
            current=record.values,
            previous=record.baseline,
            overrides=record.overrides,
            parent_identities=parent.identities if parent else (),
            reviewed_issue_year=parent.values.year_start if parent and only_issue else None,
        )
        for candidate in fetched.candidates:
            if isinstance(candidate, ProviderIssueRead) and not (
                (
                    is_gcd_unnumbered(candidate)
                    and only_issue
                    and parent
                    and parent.values.year_start
                )
                or normalize_issue_number_text(candidate.issue_number_text) == number
            ):
                return RecordPreview(label, notice="Review the provider issue number.")
    except ValueError:
        return RecordPreview(label, notice="Review the provider match and saved metadata.")

    sources = {origin.field: origin.source for origin in fetched.snapshot.origins}
    changes = []
    for key, name in fields.items():
        source = sources.get(key)
        value = getattr(fetched.snapshot.values, key)
        if key not in missing or source not in _LOCAL or missing_metadata_value(value):
            continue
        if key == "content_rating" and source != MetadataSource.GCD_LOCAL:
            continue
        changes.append(Proposal(name, _display(value), SOURCE_LABELS[source]))
    notices = []
    for outcome in fetched.outcomes:
        if outcome.status not in {SourceStatus.OK, SourceStatus.NOT_QUERIED}:
            reason = source_access_detail(outcome) or "no matching record"
            notices.append(f"{SOURCE_LABELS[outcome.source]}: {reason}.")
    if not changes and not notices:
        notices.append("No additional values found in local catalogs.")
    return RecordPreview(label, tuple(changes), " ".join(notices))


async def preview_series_enrichment(
    session: AsyncSession, series_id: int, page: int = 1
) -> EnrichmentPreview:
    """Inspect one bounded page; never invoke API, catalog discovery or write paths."""
    if page < 1 or session.new or session.dirty or session.deleted:
        raise ValueError("Preview requires a valid page and no pending changes.")
    count = (
        await session.scalar(select(func.count(Issue.id)).where(Issue.series_id == series_id)) or 0
    )
    offset = (page - 1) * PAGE_SIZE
    if offset and offset >= count:
        raise ValueError("This page is no longer available.")
    ids = tuple(
        await session.scalars(
            select(Issue.id)
            .where(Issue.series_id == series_id)
            .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
            .offset(offset)
            .limit(PAGE_SIZE)
        )
    )
    state = await read_series_refresh_state(
        session,
        series_id,
        issue_ids=ids or None,
        include_issues=bool(ids),
        allow_partial_catalog=bool(ids),
    )
    reader = MetadataSourceRegistry(
        await load_source_runtime(session, gcd_api_enabled=False, sources=_LOCAL)
    )
    await session.rollback()
    parent = state.series
    members = {issue.local_id: issue for issue in state.issues}
    records = [await _preview_record(reader, parent, None, only_issue=False)]
    # Comic Vine Local admits only two reads. Leave a slot for normal browsing.
    for pk in ids:
        records.append(await _preview_record(reader, members[pk], parent, only_issue=count == 1))
    return EnrichmentPreview(
        parent.values.title or "Untitled", parent.values.year_start, count, tuple(records)
    )

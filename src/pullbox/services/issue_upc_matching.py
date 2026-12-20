"""Edition evidence within a verified series. A barcode is never a provider identity."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import and_, case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
)
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import locg_cache, locg_editions

EditionCode = tuple[str, str]


def edition_codes(isbn: object, upc: object) -> set[EditionCode]:
    result = set()
    if book := barcode_gtin("isbn", isbn):
        result.add(("isbn", book))
    if cover := exact_cover_code(upc):
        result.add(("upc", cover))
    return result


def issue_code(row: ProviderIssueRead) -> str | None:
    return exact_cover_code(row.catalog_upc) or (
        exact_cover_code(row.edition_choices.upc) if row.edition_choices else None
    )


def catalog_codes(rows: Iterable[ProviderIssueRead]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for row in rows:
        if code := issue_code(row):
            counts[code] += 1
        if row.alternate_upcs:
            counts.update(row.alternate_upcs)
        else:
            for cover in row.alternate_covers:
                if code := exact_cover_code(cover.barcode):
                    counts[code] += 1
    return counts


async def library_codes(
    session: AsyncSession, series_id: int, numbers: dict[int, str], *, include_locg: bool
) -> dict[int, set[EditionCode]]:
    """Read selected identifiers and still-bound comparisons, not files or search hits."""
    edition = None
    if include_locg and len(numbers) == 1 and "1" in numbers.values():
        edition = await locg_editions.linked_edition(session, series_id)
    codes = await linked_codes(
        session, series_id, numbers, include_locg=include_locg, edition=edition
    )
    for pk, scheme, value in await session.execute(
        select(IssueEdition.issue_id, IssueEditionIdentifier.scheme, IssueEditionIdentifier.literal)
        .join(IssueEditionIdentifier)
        .join(Issue, Issue.id == IssueEdition.issue_id)
        .where(
            Issue.series_id == series_id,
            IssueEdition.edition_key == "library",
            IssueEditionIdentifier.scheme.in_(("upc", "isbn")),
        )
    ):
        codes[pk].update(
            edition_codes(value if scheme == "isbn" else None, value if scheme == "upc" else None)
        )
    return codes


async def linked_codes(
    session: AsyncSession,
    series_id: int,
    numbers: dict[int, str],
    *,
    include_locg: bool,
    edition: locg_editions.Edition | None,
) -> dict[int, set[EditionCode]]:
    """Only identifiers tied to the current verified parent, issue and link revisions."""
    codes: dict[int, set[EditionCode]] = defaultdict(set)
    if include_locg and edition and not edition.legacy and numbers.get(edition.issue_id) == "1":
        # A separately linked publication has no normal LOCG series observation.
        cached = await locg_cache.peek_details(
            session,
            int(edition.parent_id),
            {edition.external_id: ("1", edition.binding)},
            datetime.now(UTC),
            require_binding=frozenset({edition.external_id}),
        )
        if hit := cached.get(edition.external_id):
            codes[edition.issue_id].update(edition_codes(hit[1].isbn, hit[1].upc))

    obs = IssueProviderObservation
    child = IssueExternalIdentity
    parent = SeriesExternalIdentity
    data = obs.values_json
    locg = obs.source == "locg"
    verified_locg = and_(
        locg,
        child.identity_namespace == IdentityNamespace.LOCG,
        data["issue_id"].as_string() == child.external_id,
        data["parent_id"].as_string() == parent.external_id,
    )
    verified_api = and_(
        obs.source == data["source"].as_string(),
        or_(
            *(
                and_(
                    obs.source == source.value,
                    child.identity_namespace == source.identity_namespace,
                )
                for source in (MetadataSource.METRON_API, MetadataSource.GCD_API_V2)
            )
        ),
        data["external_id"].as_string() == child.external_id,
        data["series_external_id"].as_string() == parent.external_id,
    )
    # Select only these facts, not the potentially large story and cast payloads.
    query = (
        select(
            child.issue_id,
            case((locg, data["number"].as_string()), else_=data["issue_number_text"].as_string()),
            case(
                (locg, data["detail"]["upc"].as_string()),
                else_=data["edition_choices"]["upc"].as_string(),
            ),
            case(
                (locg, data["detail"]["isbn"].as_string()),
                else_=data["edition_choices"]["isbn"].as_string(),
            ),
        )
        .select_from(obs)
        .join(child, child.id == obs.identity_id)
        .join(parent, parent.id == obs.parent_id)
        .join(Issue, Issue.id == child.issue_id)
        .where(
            Issue.series_id == series_id,
            parent.series_id == series_id,
            child.identity_namespace == parent.identity_namespace,
            child.verification_state == IdentityVerificationState.VERIFIED,
            parent.verification_state == IdentityVerificationState.VERIFIED,
            child.revision == obs.identity_revision,
            parent.revision == obs.parent_revision,
            or_(verified_api, verified_locg) if include_locg else verified_api,
        )
    )
    if len(numbers) == 1:
        query = query.where(child.issue_id == next(iter(numbers)))
    for pk, number, upc, isbn in await session.execute(query):
        if not isinstance(number, str):
            continue
        try:
            if normalize_issue_number_text(number) != numbers.get(pk):
                continue
        except ValueError:
            continue
        codes[pk].update(edition_codes(isbn, upc))
    return codes

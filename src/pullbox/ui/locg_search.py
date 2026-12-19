"""LOCG search rows and independent ownership for series and editions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.services.locg_addresses import publication_page, series_page

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.providers.metadata.locg import Group, Publication, SeriesHit


def locg_reader(request: Request, source: str) -> LocgDiscovery | None:
    reader = getattr(getattr(getattr(request, "app", None), "state", None), "locg_discovery", None)
    if isinstance(reader, LocgDiscovery) and locg_enabled():
        return reader
    if source == "locg":
        raise HTTPException(422, "LOCG discovery is not enabled.")
    return None


def _card(
    row: SeriesHit | Publication, kind: str, label: str, publisher: str | None
) -> dict[str, Any]:
    return {
        "dom_id": f"metadata-result-locg-{kind}-{row.id}",
        "external_id": str(row.id),
        "title": row.title,
        "year_start": row.year,
        "source": "locg",
        "identity_namespace": "LOCG",
        "source_label": "LOCG (experimental)",
        "also_from_labels": [],
        "series_type": label,
        "publisher_name": publisher,
        "issue_count": None,
        "cover_url": None,
        "volume": None,
        "description": None,
        "already_added": False,
        "identity_needs_review": False,
        "library_series_id": None,
    }


@dataclass(frozen=True, slots=True)
class LocgResult:
    parent: SeriesHit
    publication: Publication | None = None

    @property
    def title(self) -> str:
        return (self.publication or self.parent).title

    @property
    def year_start(self) -> int | None:
        return (self.publication or self.parent).year


def locg_results(groups: Sequence[Group]) -> list[LocgResult]:
    rows = []
    for group in groups:
        rows.append(LocgResult(group.series))
        rows.extend(LocgResult(group.series, item) for item, _ in group.editions)
    return rows


async def locg_cards(
    session: AsyncSession, results: Sequence[LocgResult], query: str
) -> list[dict[str, Any]]:
    series = [str(r.parent.id) for r in results if r.publication is None]
    books = [str(r.publication.id) for r in results if r.publication is not None]
    owners = {}
    if series:
        claims = await session.scalars(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                SeriesExternalIdentity.external_id.in_(series),
            )
        )
        for claim in claims:
            owners["series", claim.external_id] = claim.series_id, claim.verification_state
    if books:
        book_claims = await session.execute(
            select(IssueExternalIdentity, Issue.series_id)
            .join(Issue, Issue.id == IssueExternalIdentity.issue_id)
            .where(
                IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                IssueExternalIdentity.external_id.in_(books),
            )
        )
        for book, series_id in book_claims:
            owners["publication", book.external_id] = series_id, book.verification_state
    cards = []
    for result in results:
        row = result.publication or result.parent
        kind = "publication" if result.publication else "series"
        label = (result.publication.format_label if result.publication else None) or "Series"
        card = _card(row, kind, label, result.parent.publisher)
        card.update(
            resource_url=publication_page(str(row.id), row.slug)
            if result.publication
            else series_page(result.parent),
            locg_query=query,
            locg_parent=str(result.parent.id),
            locg_publication=str(row.id) if result.publication else "",
            issue_count=1 if result.publication else result.parent.issue_count,
            locg_cover_id=row.cover_id,
            cover_url=f"/htmx/series/locg-cover/{row.cover_id}" if row.cover_id else None,
        )
        if owner := owners.get((kind, str(row.id))):
            verified = owner[1] == IdentityVerificationState.VERIFIED
            card.update(
                already_added=verified,
                identity_needs_review=not verified,
                library_series_id=owner[0],
            )
        cards.append(card)
    return cards

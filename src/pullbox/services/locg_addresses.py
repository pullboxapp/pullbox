"""Address hints owned by existing, verified LOCG identities."""

import re
from collections.abc import Iterable

from sqlalchemy import bindparam, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import LinkedPublication, Publication, SeriesHit

_ROOT = "https://leagueofcomicgeeks.com/comic/"
_SLUG = r"[a-zA-Z0-9_-]{1,200}"


def series_page(hit: SeriesHit) -> str | None:
    if not hit.slug or not re.fullmatch(_SLUG, hit.slug):
        return None
    return f"https://leagueofcomicgeeks.com/comics/series/{hit.id}/{hit.slug}"


def publication_page(key: str, slug: str | None) -> str | None:
    if not slug or not re.fullmatch(_SLUG, slug) or not re.fullmatch(r"[1-9][0-9]{0,18}", key):
        return None
    return f"{_ROOT}{key}/{slug}"


async def remember_series_address(
    session: AsyncSession,
    series_id: int,
    hit: SeriesHit,
    *,
    missing_only: bool = False,
) -> None:
    if not (page := series_page(hit)):
        return
    link = SeriesExternalIdentity
    await session.execute(
        update(link)
        .where(
            link.series_id == series_id,
            link.identity_namespace == IdentityNamespace.LOCG,
            link.external_id == str(hit.id),
            link.verification_state == IdentityVerificationState.VERIFIED,
            link.resource_url.is_(None)
            if missing_only
            else link.resource_url.is_distinct_from(page),
        )
        .values(resource_url=page)
    )


def linked_address(
    url: str | None, parent: SeriesHit, number: str, external_id: str
) -> Publication | None:
    # Rebuild the request from the confirmed ID and a single path component.
    # Never pass a stored URL, query string or alternative host to the reader.
    if not url:
        return None
    prefix = f"{_ROOT}{external_id}/"
    if not url.startswith(prefix):
        return None
    slug = url[len(prefix) :]
    if not re.fullmatch(_SLUG, slug):
        return None
    try:
        hit = LinkedPublication(
            expected_number=number,
            id=int(external_id),
            title=f"{parent.title} #{number}",
            slug=slug,
        )
    except ValueError:
        return None
    return hit if hit.matches_issue(number) else None


async def remember_addresses(
    session: AsyncSession, rows: Iterable[tuple[int, int, str | None]]
) -> None:
    """Fill missing addresses only, inside the caller's confirmed-link transaction."""
    values = [
        {"local": local_id, "external": str(external_id), "address": f"{_ROOT}{external_id}/{slug}"}
        for local_id, external_id, slug in rows
        if slug and re.fullmatch(_SLUG, slug)
    ]
    if not values:
        return
    # A large series uses one executemany, not a query for each issue.
    table = IssueExternalIdentity.metadata.tables[IssueExternalIdentity.__tablename__]
    await session.execute(
        update(table)
        .where(
            table.c.issue_id == bindparam("local"),
            table.c.external_id == bindparam("external"),
            table.c.identity_namespace == IdentityNamespace.LOCG,
            table.c.verification_state == IdentityVerificationState.VERIFIED,
            table.c.resource_url.is_(None),
        )
        .values(resource_url=bindparam("address")),
        values,
    )

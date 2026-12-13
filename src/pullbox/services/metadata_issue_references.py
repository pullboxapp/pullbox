"""Ordered, accepted issue references. These URLs are never fetched."""

from itertools import batched

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueReferenceLink
from pullbox.schemas.metadata_issue_links import IssueWebLink
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

type References = tuple[IssueWebLink, ...]


def accepted_references(snapshot: MetadataSnapshot | None) -> References:
    if (
        snapshot
        and snapshot.values.web_links
        and any(
            origin.field == "web_links" and (origin.user_override or origin.provider_managed)
            for origin in snapshot.origins
        )
    ):
        return snapshot.values.web_links
    return ()


async def write_references(session: AsyncSession, changes: dict[int, References]) -> None:
    if not changes:
        return
    # Replace the list in the baseline transaction so a primary change cannot
    # temporarily give an issue two primary links.
    await session.execute(
        delete(IssueReferenceLink).where(IssueReferenceLink.issue_id.in_(list(changes)))
    )
    rows = (
        dict(issue_id=issue, position=pos, url=link.url, is_primary=link.primary)
        for issue, links in changes.items()
        for pos, link in enumerate(links)
    )
    for chunk in batched(rows, 500):
        await session.execute(insert(IssueReferenceLink), list(chunk))


async def read_references(
    session: AsyncSession, issue_ids: list[int]
) -> dict[int, list[IssueWebLink]]:
    results: dict[int, list[IssueWebLink]] = {}
    row = IssueReferenceLink
    for chunk in batched(issue_ids, 500):
        query = (
            select(row.issue_id, row.position, row.url, row.is_primary)
            .where(row.issue_id.in_(chunk))
            .order_by(row.issue_id, row.position)
        )
        for issue, position, url, primary in await session.execute(query):
            entries = results.setdefault(issue, [])
            if position != len(entries):
                raise ValueError("Reference links changed. Review the issue before saving.")
            try:
                entries.append(IssueWebLink(url=url, primary=primary))
            except ValueError:
                # A modified URL could include credentials. Do not echo it.
                raise ValueError(
                    "Reference links changed. Review the issue before saving."
                ) from None
    return results

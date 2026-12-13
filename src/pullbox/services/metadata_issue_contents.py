"""Persist occurrences only inside the issue refresh's revalidated write scope."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueContent
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services.metadata_content_appearances import save_content_appearances
from pullbox.services.metadata_content_attribution import save_content_attribution
from pullbox.services.metadata_content_references import save_content_references


async def save_issue_contents(
    session: AsyncSession, issue_id: int, profile: ProviderIssueRead
) -> None:
    entries = profile.indexed_contents
    if not entries or profile.source is not MetadataSource.GCD_LOCAL:
        return
    existing = await session.scalars(
        select(IssueContent)
        .where(IssueContent.issue_id == issue_id, IssueContent.source == profile.source.value)
        .execution_options(populate_existing=True)
    )
    saved = {item.external_id: item for item in existing}
    # A changed parent or shortened index isn't authority to replace or delete rows.
    if not saved.keys() <= {entry.external_id for entry in entries} or any(
        item.issue_external_id != profile.external_id
        or item.series_external_id != profile.series_external_id
        for item in saved.values()
    ):
        return
    for entry in entries:
        current = saved.get(entry.external_id)
        if current is None:
            current = IssueContent(
                issue_id=issue_id,
                source=profile.source.value,
                issue_external_id=profile.external_id,
                series_external_id=profile.series_external_id,
                **entry.model_dump(),
            )
            session.add(current)
            saved[entry.external_id] = current
            continue
        for key, value in entry.model_dump(exclude_none=True).items():
            if key == "title_inferred" and entry.title is None:
                continue
            if key == "page_count_uncertain" and entry.page_count_thousandths is None:
                continue
            setattr(current, key, value)
    if any(
        e.credits or e.genres or e.keywords or e.appearances or e.arc_references or e.reprints
        for e in entries
    ):
        await session.flush()
        by_id = {saved[e.external_id].id: e for e in entries}
        await save_content_attribution(session, by_id)
        await save_content_appearances(session, by_id)
        await save_content_references(session, by_id)

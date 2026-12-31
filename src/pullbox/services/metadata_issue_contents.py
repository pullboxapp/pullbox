"""Persist occurrences only inside the issue refresh's revalidated write scope."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueContent
from pullbox.schemas.metadata_sources import IndexedContent, ProviderIssueRead
from pullbox.services import creator_index, registry_owner
from pullbox.services.character_lifecycle import retire_unused
from pullbox.services.character_registry import index_stories
from pullbox.services.creator_registry import index_credits, locg_stories
from pullbox.services.metadata_content_appearances import save_content_appearances
from pullbox.services.metadata_content_attribution import save_content_attribution
from pullbox.services.metadata_content_references import save_content_references
from pullbox.services.subject_registry import index_content


async def save_issue_contents(
    session: AsyncSession, issue_id: int, profile: ProviderIssueRead
) -> None:
    entries = profile.indexed_contents
    if not entries or profile.source not in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}:
        return
    await save_index(
        session,
        issue_id,
        profile.source.value,
        profile.external_id,
        profile.series_external_id,
        entries,
    )


async def save_index(
    session: AsyncSession,
    issue_id: int,
    source: str,
    external_id: str,
    series_external_id: str,
    entries: tuple[IndexedContent, ...],
    *,
    missing_only: bool = False,
) -> bool:
    """Accept a whole index or decline it before writing dependent relationships."""
    if not entries:
        return False
    if missing_only:
        if source not in ("locg", "gcd_local"):
            return False
        namespace = "locg" if source == "locg" else "gcd"
        if not await registry_owner.resolve(
            session, issue_id, namespace, external_id, series_external_id
        ):
            return False
    existing = await session.scalars(
        select(IssueContent)
        .where(IssueContent.issue_id == issue_id, IssueContent.source == source)
        .execution_options(populate_existing=True)
    )
    saved = {item.external_id: item for item in existing}
    # A changed parent or shortened index isn't authority to replace or delete rows.
    incoming = {entry.external_id: entry for entry in entries}
    if (
        len(incoming) != len(entries)
        or not saved.keys() <= incoming.keys()
        or any(
            item.issue_external_id != external_id or item.series_external_id != series_external_id
            for item in saved.values()
        )
    ):
        return False
    # Discovery can complete a partial index, not reinterpret or reorder it.
    if missing_only and (
        len({e.sequence_number for e in entries}) != len(entries)
        or any(
            item.sequence_number != incoming[key].sequence_number
            or item.content_type != incoming[key].content_type
            for key, item in saved.items()
        )
    ):
        return False
    for entry in entries:
        columns = entry.model_dump(
            exclude={"credits", "appearances", "cast_incomplete", "credits_incomplete"}
        )
        if source in {MetadataSource.GCD_LOCAL.value, MetadataSource.GCD_API_V2.value}:
            columns["content_kind"] = gcd_kind(entry.content_type)
        elif source == "locg":
            columns["content_kind"] = locg_kind(entry.content_type)
        current = saved.get(entry.external_id)
        if current is None:
            current = IssueContent(
                issue_id=issue_id,
                source=source,
                issue_external_id=external_id,
                series_external_id=series_external_id,
                **columns,
            )
            session.add(current)
            saved[entry.external_id] = current
            continue
        if missing_only:
            continue
        for key, value in columns.items():
            if value is None:
                continue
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
        await save_content_attribution(session, by_id, missing_only=missing_only)
        if not missing_only:
            await creator_index.reconcile_text_credits(
                session, issue_id, source, external_id, series_external_id, list(saved.values())
            )
        if missing_only and any(e.credits for e in entries):
            # Use the accepted credits, never a conflicting incoming group.
            credits = await creator_index.saved_credits(
                session, issue_id, source, external_id, series_external_id
            )
            await index_credits(
                session,
                issue_id,
                source,
                external_id,
                series_external_id,
                credits,
                missing_content_only=True,
            )
        elif source == "locg" and not missing_only:
            await index_credits(
                session,
                issue_id,
                source,
                external_id,
                series_external_id,
                locg_stories(entries),
            )
        previous = await save_content_appearances(session, by_id, missing_only=missing_only)
        await save_content_references(session, by_id, missing_only=missing_only)
        if source in ("locg", "gcd_local"):
            await index_stories(session, issue_id, source, external_id, series_external_id, by_id)
        if any(a.kind != "characters" or a.teams for e in entries for a in e.appearances):
            await index_content(session, issue_id)
        await retire_unused(session, previous)
    return True

"""Repair derived content relationships from a selected, already verified local index."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.content_classification import locg_kind
from pullbox.models import IssueContent
from pullbox.providers.metadata.locg_contents import title_list
from pullbox.services import creator_index, registry_owner
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_assembly import supplement
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_writer_identity import metadata_write_scope


@dataclass(frozen=True)
class ContentChanges:
    title_lists: tuple[int, ...]
    credit_scopes: int


async def _titles(
    db: AsyncSession, iid: int, issue: str, parent: str, rows: list[IssueContent]
) -> MetadataBaselineWrite | None:
    if any(
        row.sequence_number != index or locg_kind(row.content_type) != row.content_kind
        for index, row in enumerate(rows, 1)
    ):
        return None
    titles = title_list(r.title for r in rows if r.content_kind == "story" and not r.title_inferred)
    if not titles or not await registry_owner.resolve(db, iid, "locg", issue, parent):
        return None
    state = await issue_editor_state(db, iid, lock=True)
    member = state.issues[0]
    before = member.baseline
    if (
        not before
        or set(before.identities) != set(member.identities)
        or "story_titles" in member.overrides
        or before.values.story_titles != member.values.story_titles
        or before.values.story_titles == titles
    ):
        return None
    origin = next((o for o in before.origins if o.field == "story_titles"), None)
    if before.values.story_titles:
        # Only reverse the exact former projection. A similar list is not evidence.
        if not origin or not origin.provider_managed or origin.copied_from != "locg":
            return None
        legacy = title_list(
            r.title
            for r in rows
            if (r.content_kind == "story" or r.content_type == "Text Story")
            and not r.title_inferred
        )
        if before.values.story_titles != legacy:
            return None
    elif origin:
        return None
    checked = (
        origin.observed_at if origin and origin.observed_at else max(r.updated_at for r in rows)
    )
    after = supplement(before, {"story_titles": titles}, checked, state.policies)
    if after == before:
        return None
    return MetadataBaselineWrite(iid, after, member.baseline_revision)


async def reconcile_content(db: AsyncSession, issue_ids: Sequence[int]) -> ContentChanges:
    """Revalidate a bounded selection and publish only derived fields, never provider evidence."""
    if len(issue_ids) > 200:
        raise ValueError("Reconcile at most 200 issues per transaction")
    async with metadata_write_scope(db):
        grouped: dict[tuple[int, str], list[IssueContent]] = defaultdict(list)
        for row in await db.scalars(
            select(IssueContent)
            .where(IssueContent.issue_id.in_(issue_ids))
            .order_by(IssueContent.issue_id, IssueContent.source, IssueContent.sequence_number)
            .execution_options(populate_existing=True)
            .with_for_update()
        ):
            grouped[row.issue_id, row.source].append(row)
        writes = []
        scopes = 0
        for (iid, source), rows in grouped.items():
            owners = {(r.issue_external_id, r.series_external_id) for r in rows}
            if len(owners) != 1:
                continue
            issue, parent = owners.pop()
            scopes += await creator_index.reconcile_text_credits(
                db, iid, source, issue, parent, rows
            )
            if source == "locg" and (write := await _titles(db, iid, issue, parent, rows)):
                writes.append(write)
        await save_metadata_baselines(db, writes, workflow="reconcile")
        return ContentChanges(tuple(write.local_id for write in writes), scopes)

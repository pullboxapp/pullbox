"""Export story occurrences with their own credits, not as issue-wide observations."""

from collections import defaultdict
from itertools import batched
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueContent, IssueLabelName
from pullbox.models.content_attribution import ContentAppearance, ContentCredit, ContentLabel
from pullbox.models.content_references import ContentArcReference, ContentReprint
from pullbox.services.label_inheritance import Stories, StoryLabels, story_label_consensus
from pullbox.utilities.export_links import Links

type Entry = dict[str, Any]


async def read_contents(
    session: AsyncSession,
    owners: dict[int, int],
    series_links: Links,
    issue_links: Links,
    *,
    include_entries: bool,
) -> tuple[dict[int, list[Entry]], dict[int, StoryLabels]]:
    """Require both current IDs. Keep provider records distinct, even for the same title."""
    entries: dict[int, list[Entry]] = defaultdict(list)
    labels: dict[int, Stories] = defaultdict(lambda: defaultdict(dict))
    by_id: dict[int, Entry] = {}
    query = (
        select(IssueContent)
        .where(IssueContent.issue_id.in_(owners))
        .order_by(
            IssueContent.issue_id,
            IssueContent.sequence_number,
            IssueContent.source,
            IssueContent.id,
        )
    )
    if not include_entries:
        query = query.where(IssueContent.content_kind == "story", IssueContent.source != "locg")
    for row in await session.scalars(query):
        iid = row.issue_id
        if row.source in (MetadataSource.GCD_LOCAL.value, MetadataSource.GCD_API_V2.value):
            ns = "gcd"
        elif row.source == "locg":
            ns = "locg"
        else:
            continue
        if (
            issue_links.get(iid, {}).get(f"issue_{ns}_id") != row.issue_external_id
            or series_links.get(owners[iid], {}).get(f"series_{ns}_id") != row.series_external_id
        ):
            continue
        entry: Entry = {"genres": [], "keywords": []}
        by_id[row.id] = entry
        if ns == "gcd" and row.content_kind == "story":
            labels[iid][row.external_id][row.id] = entry
        if include_entries:
            entry.update(
                source=row.source,
                external_id=row.external_id,
                sequence=row.sequence_number,
                kind=row.content_kind or "unclassified",
                type=row.content_type,
                title=row.title,
                title_inferred=row.title_inferred,
                feature=row.feature,
                synopsis=row.synopsis,
                credits=[],
                appearances=[],
                story_arcs=[],
                reprints=[],
            )
            entries[iid].append(entry)
    for chunk in batched(by_id, 400):
        for cid, kind, name in await session.execute(
            select(ContentLabel.content_id, ContentLabel.kind, IssueLabelName.name)
            .join(IssueLabelName, IssueLabelName.id == ContentLabel.label_id)
            .where(ContentLabel.content_id.in_(chunk))
            .order_by(ContentLabel.content_id, ContentLabel.kind, ContentLabel.position)
        ):
            by_id[cid][kind].append(name)
        if include_entries:
            await _relationships(session, chunk, by_id)
    return entries, {
        iid: StoryLabels(
            story_label_consensus(rows, "genres"), story_label_consensus(rows, "keywords")
        )
        for iid, rows in labels.items()
    }


async def _relationships(
    db: AsyncSession, chunk: tuple[int, ...], entries: dict[int, Entry]
) -> None:
    for credit in await db.scalars(
        select(ContentCredit)
        .where(ContentCredit.content_id.in_(chunk))
        .order_by(ContentCredit.content_id, ContentCredit.position)
    ):
        entries[credit.content_id]["credits"].append(
            {
                "name": credit.creator_name or credit.literal_text,
                "credited_as": credit.credited_as or credit.credit_name,
                "role": credit.role,
                "creator_id": credit.creator_external_id,
                "uncertain": credit.uncertain,
            }
        )
    for person in await db.scalars(
        select(ContentAppearance)
        .where(ContentAppearance.content_id.in_(chunk))
        .order_by(ContentAppearance.content_id, ContentAppearance.kind, ContentAppearance.position)
    ):
        entries[person.content_id]["appearances"].append(
            {
                "kind": person.kind,
                "name": person.name,
                "alternate_name": person.alternate_name,
                "external_id": person.resource_external_id,
                "role": person.role,
                "designation": person.designation,
            }
        )
    for arc in await db.scalars(
        select(ContentArcReference)
        .where(ContentArcReference.content_id.in_(chunk))
        .order_by(ContentArcReference.id)
    ):
        entries[arc.content_id]["story_arcs"].append(
            {"name": arc.name, "external_id": arc.arc_external_id}
        )
    for ref in await db.scalars(
        select(ContentReprint)
        .where(ContentReprint.content_id.in_(chunk))
        .order_by(ContentReprint.id)
    ):
        entries[ref.content_id]["reprints"].append(
            {
                "direction": ref.direction,
                "issue_id": ref.related_issue_external_id,
                "story_id": ref.related_story_external_id,
            }
        )

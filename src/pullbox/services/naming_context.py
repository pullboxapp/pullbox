"""Build bounded naming inputs from library records, without contacting providers."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.naming_fields import NamingMetadata
from pullbox.models.issue import Issue, IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publisher import Imprint
from pullbox.services.locg_editions import linked_editions
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_editions import read_editions
from pullbox.services.publication_classification import PublicationTarget, classifications

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.import_file_edition import FilePublication
    from pullbox.core.metadata_identity import ExternalIdentityRef
    from pullbox.models.series import Series

_BATCH = 300
_VERIFIED = IdentityVerificationState.VERIFIED
_BOOKS = (
    IssueType.TPB,
    IssueType.VOLUME,
    IssueType.GN,
    IssueType.OGN,
    IssueType.HC,
    IssueType.OMNIBUS,
    IssueType.COMPENDIUM,
    IssueType.DELUXE,
)


async def series_contexts(
    session: AsyncSession, series: Sequence[Series], template: str
) -> dict[int, NamingMetadata]:
    result = {}
    need_ids = "SeriesId" in template
    need_facts = any(
        "{" + token in template
        for token in (
            "PublicationType",
            "PublishingFormat",
            "Binding",
            "EditionType",
            "Construction",
        )
    )
    if not (need_ids or need_facts or "{Imprint}" in template):
        return {}
    for start in range(0, len(series), _BATCH):
        batch = series[start : start + _BATCH]
        ids = tuple(row.id for row in batch)
        links: dict[int, dict[str, str]] = defaultdict(dict)
        if need_ids:
            for sid, namespace, value in await session.execute(
                select(
                    SeriesExternalIdentity.series_id,
                    SeriesExternalIdentity.identity_namespace,
                    SeriesExternalIdentity.external_id,
                ).where(
                    SeriesExternalIdentity.series_id.in_(ids),
                    SeriesExternalIdentity.verification_state == _VERIFIED,
                )
            ):
                links[sid][namespace] = value
            # The issue link identifies a printing, never the parent directory.
            for sid, edition in (await linked_editions(session, ids)).items():
                links[sid][IdentityNamespace.LOCG] = edition.parent_id
        imprints = {}
        if "{Imprint}" in template:
            imprints = dict(
                (
                    await session.execute(
                        select(Imprint.id, Imprint.name).where(
                            Imprint.id.in_([row.imprint_id for row in batch if row.imprint_id])
                        )
                    )
                )
                .tuples()
                .all()
            )
        facts = {}
        if need_facts:
            facts = dict(
                zip(
                    ids,
                    await classifications(
                        session,
                        [PublicationTarget(row.id, row.series_type, row.binding) for row in batch],
                        editor=True,
                    ),
                    strict=True,
                )
            )
        for row in batch:
            data = NamingMetadata(
                series_ids=links[row.id],
                fields={"Imprint": imprints.get(row.imprint_id, "") if row.imprint_id else ""},
            )
            result[row.id] = replace(data, facts=facts[row.id]) if need_facts else data
    return result


async def folder_context(
    session: AsyncSession,
    series: Series,
    template: str,
    *,
    source: ExternalIdentityRef | None = None,
    comicvine_id: int | None = None,
) -> NamingMetadata:
    data = (await series_contexts(session, [series], template)).get(series.id, NamingMetadata())
    # Creation can precede the insert of the selected series link. An edition
    # ref, however, must never be substituted for its verified LOCG parent.
    if source and source.entity_kind == MetadataEntityKind.SERIES:
        return replace(data, series_ids={**data.series_ids, source.namespace: source.external_id})
    if comicvine_id:
        return replace(data, series_ids={**data.series_ids, "comicvine": str(comicvine_id)})
    return data


async def issue_contexts(
    session: AsyncSession, pairs: Sequence[tuple[Issue, Series]], templates: str
) -> dict[int, NamingMetadata]:
    result: dict[int, NamingMetadata] = {}
    for start in range(0, len(pairs), _BATCH):
        batch = pairs[start : start + _BATCH]
        series = {row.id: row for _, row in batch}
        ids = [i.id for i, _ in batch]
        targets = [
            PublicationTarget(row.id, row.series_type, row.binding, i.id, i.issue_type)
            for i, row in batch
        ]
        baselines = await load_metadata_baselines(session, MetadataEntityKind.ISSUE, set(ids))
        # The caller supplies only THIS copy's facts, never another owned copy.
        facts = await classifications(
            session, targets, editor=True, issue_values=baselines, include_registered_file=False
        )
        counts = dict(
            (
                await session.execute(
                    select(Issue.series_id, func.count())
                    .where(Issue.series_id.in_(series.keys()), Issue.issue_type.in_(_BOOKS))
                    .group_by(Issue.series_id)
                )
            )
            .tuples()
            .all()
        )
        links: dict[int, dict[str, str]] = defaultdict(dict)
        if "IssueId" in templates:
            for iid, namespace, value in await session.execute(
                select(
                    IssueExternalIdentity.issue_id,
                    IssueExternalIdentity.identity_namespace,
                    IssueExternalIdentity.external_id,
                ).where(
                    IssueExternalIdentity.issue_id.in_(ids),
                    IssueExternalIdentity.verification_state == _VERIFIED,
                )
            ):
                links[iid][namespace] = value
        parents = await series_contexts(
            session,
            list(series.values()),
            ("{SeriesIds}" if "SeriesId" in templates else "")
            + ("{Imprint}" if "{Imprint}" in templates else ""),
        )
        imprints = {}
        if "{Imprint}" in templates:
            imprints = dict(
                (
                    await session.execute(
                        select(Imprint.id, Imprint.name).where(
                            Imprint.id.in_([i.imprint_id for i, _ in batch if i.imprint_id])
                        )
                    )
                )
                .tuples()
                .all()
            )
        editions = (
            await read_editions(session, ids)
            if any(token in templates for token in ("{ISBN}", "{UPC}", "{Printing}"))
            else {}
        )
        for (issue, row), details in zip(batch, facts, strict=True):
            parent = parents.get(row.id, NamingMetadata())
            fields = dict(parent.fields)
            baseline = baselines.get(issue.id)
            if issue.imprint_id:
                fields["Imprint"] = imprints.get(issue.imprint_id, "")
            elif baseline and any(
                o.field == "imprint" and o.user_override for o in baseline.snapshot.origins
            ):
                fields.pop("Imprint", None)
            edition = editions.get(issue.id, {})
            for key in ("ISBN", "UPC", "Printing"):
                fields[key] = edition.get(key.lower()) or ""
            result[issue.id] = NamingMetadata(
                facts=details,
                series_ids=parent.series_ids,
                issue_ids=links[issue.id],
                fields=fields,
                collection_count=counts.get(row.id, 0),
            )
    return result


def for_copy(
    issue: Issue,
    data: NamingMetadata,
    publication: FilePublication | None,
) -> tuple[str, NamingMetadata]:
    """Keep overrides local to this naming decision; never change a catalog type."""
    fallback = issue.issue_type.value
    if publication and publication.issue_id == issue.id:
        fallback = publication.naming_type(fallback)
        values = publication.model_dump(
            exclude={"issue_id", "issue_type", "reviewed"}, exclude_defaults=True
        )
        data = replace(data, facts=data.facts.model_copy(update=values))
    return data.naming_type(fallback), data

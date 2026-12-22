"""Read verified story evidence separately from explicit issue and series labels."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import and_, select

from pullbox.core.genres import normalize_genres
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import IssueContent, IssueLabelName
from pullbox.models.content_attribution import ContentLabel
from pullbox.schemas.metadata_labels import GenreProjection, selectable_labels

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.archive_metadata import ArchiveMetadataFiles
    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_publication import ArchivePublicationPlan
    from pullbox.services.metadata_series_refresh_state import (
        RefreshEntityState,
        SeriesRefreshState,
    )


async def story_consensus(
    session: AsyncSession, parent: RefreshEntityState, issues: list[RefreshEntityState]
) -> dict[int, tuple[str, ...]]:
    # Only GCD currently supplies indexed story genres. Local/API index the same stories.
    if parent.values.genres:
        return {}
    series_id = next(
        (r.external_id for r in parent.identities if r.namespace == IdentityNamespace.GCD), None
    )
    if not series_id:
        return {}
    verified = {
        issue.local_id: ref.external_id
        for issue in issues
        if not issue.values.genres
        for ref in issue.identities
        if ref.namespace == IdentityNamespace.GCD
    }
    result = {}
    for chunk in batched(verified, 400):
        query = (
            select(
                IssueContent.issue_id,
                IssueContent.issue_external_id,
                IssueContent.external_id,
                IssueContent.id,
                IssueLabelName.name,
            )
            .outerjoin(
                ContentLabel,
                and_(ContentLabel.content_id == IssueContent.id, ContentLabel.kind == "genres"),
            )
            .outerjoin(IssueLabelName, IssueLabelName.id == ContentLabel.label_id)
            .where(
                IssueContent.issue_id.in_(chunk),
                IssueContent.series_external_id == series_id,
                IssueContent.source.in_(
                    (MetadataSource.GCD_LOCAL.value, MetadataSource.GCD_API_V2.value)
                ),
                IssueContent.content_kind == "story",
            )
            .order_by(IssueContent.sequence_number, IssueContent.id, ContentLabel.position)
        )
        rows: dict[int, dict[str, dict[int, list[str]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(list))
        )
        for iid, linked_issue, external, row, name in await session.execute(query):
            if linked_issue != verified[iid]:
                continue
            names = rows[iid][external][row]
            if name:
                names.append(name)
        for iid, stories in rows.items():
            if not all(any(s.values()) for s in stories.values()):
                continue
            candidates = [
                normalize_genres(labels)
                for story in stories.values()
                for labels in story.values()
                if labels
            ]
            if len({frozenset(labels) for labels in candidates}) == 1 and selectable_labels(
                candidates[0]
            ):
                result[iid] = candidates[0]
    return result


def inherited_genres(state: SeriesRefreshState) -> GenreProjection | None:
    member = state.issues[0]
    if (
        member.values.genres
        or "genres" in member.overrides
        or (
            member.baseline
            and any(o.field == "genres" and o.user_override for o in member.baseline.origins)
        )
    ):
        return None
    if state.series.values.genres:
        return GenreProjection(source="series", names=normalize_genres(state.series.values.genres))
    if member.story_genres:
        return GenreProjection(source="stories", names=member.story_genres)
    return None


def _projection(state: SeriesRefreshState, *, previously_inherited: bool) -> GenreProjection | None:
    inherited = inherited_genres(state)
    if inherited or not previously_inherited:
        return inherited
    explicit = state.issues[0].values.genres
    return GenreProjection(source="issue" if explicit else "clear", names=explicit)


async def file_genres(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles, *, sync: bool
) -> GenreProjection | None:
    from pullbox.services.archive_metadata_preservation import embedded_labels, preserved_roots
    from pullbox.services.archive_metadata_publication import verified_source_digest
    from pullbox.services.managed_appearance_sync import last_managed_write

    state = target.binding.metadata
    ci, mi = await asyncio.to_thread(preserved_roots, files, allow_price_review=True)
    if ci.find("Genre") is None and mi.find("Genres") is None:
        return inherited_genres(state) if sync else None
    # Matching text alone is not provenance. Never adopt an existing native list.
    previous = await last_managed_write(session, target)
    await session.commit()
    if not previous or not (prior := previous.genre_projection) or not prior.names:
        return None
    if prior.source not in {"series", "stories"}:
        return None
    if (
        embedded_labels(ci, "Genre") != prior.names
        or embedded_labels(mi, "Genres/Genre") != prior.names
    ):
        return None
    desired = _projection(state, previously_inherited=True) if sync else prior
    assert desired is not None
    if (
        desired.names != prior.names
        and await verified_source_digest(target) != previous.output_digest
    ):
        return None
    return desired.model_copy(update={"previous": prior.names})


async def require_genre_proof(session: AsyncSession, plan: ArchivePublicationPlan) -> None:
    from pullbox.services.archive_metadata_publication import ArchivePublicationError
    from pullbox.services.managed_appearance_sync import last_managed_write

    projection = plan.genre_projection
    if not projection:
        return
    if projection.previous:
        previous = await last_managed_write(session, plan.target)
        if not (
            previous
            and previous.output_digest == plan.source_digest
            and previous.genre_projection
            and previous.genre_projection.names == projection.previous
            and previous.genre_projection.source in {"series", "stories"}
        ):
            raise ArchivePublicationError("approval_changed")
    if plan.propagation_fields is not None and "genres" not in plan.propagation_fields:
        if not projection.previous or projection.names != projection.previous:
            raise ArchivePublicationError("approval_changed")
        return
    state = plan.target.binding.metadata
    desired = _projection(state, previously_inherited=bool(projection.previous))
    if not desired or desired.names != projection.names or desired.source != projection.source:
        raise ArchivePublicationError("approval_changed")

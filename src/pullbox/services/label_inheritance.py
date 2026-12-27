"""Read dynamic defaults without promoting story or series labels to owned issue data."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Literal, NamedTuple

from sqlalchemy import select

from pullbox.core.genres import normalize_genres
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import IssueContent, IssueLabelName
from pullbox.models.content_attribution import ContentLabel
from pullbox.schemas.metadata_labels import normalize_keywords, selectable_labels

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.metadata_series_refresh_state import (
        RefreshEntityState,
        SeriesRefreshState,
    )


type LabelKind = Literal["genres", "keywords"]


@dataclass(frozen=True)
class StoryLabels:
    genres: tuple[str, ...]
    keywords: tuple[str, ...]


class KeywordDefault(NamedTuple):
    source: Literal["series", "stories"]
    names: tuple[str, ...]


def can_inherit(member: RefreshEntityState, field: LabelKind) -> bool:
    if getattr(member.values, field) or field in member.overrides:
        return False
    return not member.baseline or not any(
        o.field == field and o.user_override for o in member.baseline.origins
    )


def inherited_keywords(state: SeriesRefreshState) -> KeywordDefault | None:
    member = state.issues[0]
    if not can_inherit(member, "keywords"):
        return None
    if names := state.series.values.keywords:
        try:
            return KeywordDefault("series", normalize_keywords(names))
        except ValueError:
            # Ambiguous legacy labels aren't authority for a different list.
            return None
    if member.story_keywords:
        return KeywordDefault("stories", member.story_keywords)
    return None


type Stories = dict[str, dict[int, dict[str, list[str]]]]


def story_label_consensus(stories: Stories, kind: LabelKind) -> tuple[str, ...]:
    # Local and API records for the same GCD story are copies, not separate stories.
    # Each story needs evidence; every populated copy must agree on the entire set.
    first: tuple[str, ...] = ()
    expected: frozenset[str] | None = None
    for copies in stories.values():
        found = False
        for labels in copies.values():
            if not (raw := labels.get(kind)):
                continue
            found = True
            if kind == "genres":
                names = normalize_genres(raw)
                key = frozenset(names)
            else:
                try:
                    names = normalize_keywords(raw)
                except ValueError:
                    return ()
                key = frozenset(name.casefold() for name in names)
            if expected is None:
                first, expected = names, key
            elif key != expected:
                return ()
        if not found:
            return ()
    if kind == "genres" and not selectable_labels(first):
        return ()
    return first


async def story_consensus(
    session: AsyncSession, parent: RefreshEntityState, issues: list[RefreshEntityState]
) -> dict[int, StoryLabels]:
    if parent.values.genres and parent.values.keywords:
        return {}
    series_id = next(
        (r.external_id for r in parent.identities if r.namespace == IdentityNamespace.GCD), None
    )
    if not series_id:
        return {}
    genre_ids = {i.local_id for i in issues if not parent.values.genres and not i.values.genres}
    keyword_ids = {
        i.local_id for i in issues if not parent.values.keywords and can_inherit(i, "keywords")
    }
    verified = {
        issue.local_id: ref.external_id
        for issue in issues
        if issue.local_id in genre_ids or issue.local_id in keyword_ids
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
                ContentLabel.kind,
                IssueLabelName.name,
            )
            .outerjoin(ContentLabel, ContentLabel.content_id == IssueContent.id)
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
        rows: dict[int, Stories] = defaultdict(lambda: defaultdict(dict))
        for iid, linked_issue, external, row, kind, name in await session.execute(query):
            if linked_issue != verified[iid]:
                continue
            labels = rows[iid][external].setdefault(row, {})
            if kind and name:
                labels.setdefault(kind, []).append(name)
        for iid, stories in rows.items():
            result[iid] = StoryLabels(
                story_label_consensus(stories, "genres") if iid in genre_ids else (),
                story_label_consensus(stories, "keywords") if iid in keyword_ids else (),
            )
    return result

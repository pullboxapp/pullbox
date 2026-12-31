"""Issue title evidence from classified provider contents, not flattened title lists."""

import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.publication import comicvine_label
from pullbox.models import IssueContent
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedContent, ProviderIssueRead

type Inferences = frozenset[tuple[str, str, str, str]]


def reported_inferences(profiles: Sequence[ProviderIssueRead]) -> Inferences:
    return frozenset(
        (p.series_external_id, p.external_id, e.external_id, e.title)
        for p in profiles
        if p.source.identity_namespace == IdentityNamespace.GCD
        for e in p.indexed_contents or ()
        if e.title and e.title_inferred
    )


async def gcd_inferences(
    db: AsyncSession, issue_id: int, profiles: Sequence[ProviderIssueRead]
) -> Inferences:
    """A missing API flag is not proof against an inferred title in the companion index."""
    gcd = [p for p in profiles if p.source.identity_namespace == IdentityNamespace.GCD]
    if not gcd:
        return frozenset()
    missing = {"gcd_api_v2", "gcd_local"} - {p.source.value for p in gcd if p.indexed_contents}
    if not missing:
        return reported_inferences(gcd)
    row = IssueContent
    saved = await db.execute(
        select(row.series_external_id, row.issue_external_id, row.external_id, row.title).where(
            row.issue_id == issue_id,
            row.source.in_(missing),
            row.title_inferred.is_(True),
        )
    )
    return reported_inferences(gcd) | frozenset(
        (parent, issue, entry, title) for parent, issue, entry, title in saved if title
    )


def profile_story_title(
    profile: ProviderIssueRead, inferred: Inferences = frozenset()
) -> str | None:
    entries = profile.indexed_contents
    title = (
        single_story_title(entries)
        if entries is not None
        else eligible_story_title(profile.story_title_choice)
    )
    if title and inferred and profile.source.identity_namespace == IdentityNamespace.GCD:
        # Retained comparisons may have only a label. Don't promote a disputed
        # label without its original occurrence ID to disambiguate it.
        for parent, issue, entry, label in inferred:
            if (parent, issue, label) != (profile.series_external_id, profile.external_id, title):
                continue
            if entries is None or any(
                e.external_id == entry and gcd_kind(e.content_type) == "story" for e in entries
            ):
                return None
    return title


def eligible_story_title(value: str | None) -> str | None:
    """Screen a fallback only; never change the story or an explicit issue title."""
    title = (value or "").strip()
    if (
        not title
        or not title.isprintable()
        or title.casefold() in {"untitled", "[untitled]", "(untitled)"}
    ):
        return None
    if ":" not in title and comicvine_label(title):
        return None
    return title


def single_story_title(entries: Sequence[IndexedContent] | None) -> str | None:
    # Count before inspecting titles: an untitled second comic is still ambiguous.
    story = None
    for entry in entries or ():
        classify = locg_kind if isinstance(entry, LocgContent) else gcd_kind
        kind = classify(entry.content_type)
        if kind == "unclassified":
            return None
        if kind == "story":
            if story is not None:
                return None
            story = entry
    if story is None or story.title_inferred:
        return None
    title = eligible_story_title(story.title)
    # A linked original can be listed by its issue reference instead of a story name.
    if (
        isinstance(story, LocgContent)
        and story.related_issue_external_id
        and title
        and re.search(r"(?:^|\s)#\d+(?:\.\d+)?[a-zA-Z]?$", title)
    ):
        return None
    return title

"""Read-only comparison of accepted issue names with verified content appearances."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models import (
    ContentAppearance,
    Issue,
    IssueAppearance,
    IssueCharacterDecision,
    IssueContent,
    LibraryCharacter,
    Series,
)
from pullbox.services.character_registry import appearances
from pullbox.services.identity_names import normalized
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_issue_appearances import accepted_appearances, read_appearances
from pullbox.services.relationship_projection import character_memberships

PAGE_SIZE = 20
_SOURCES = {"locg": "LOCG", "gcd_local": "GCD Local"}


@dataclass(frozen=True)
class Entry:
    kind: str
    title: str | None


@dataclass(frozen=True)
class Member:
    name: str
    entries: tuple[Entry, ...]
    other_evidence: bool


@dataclass(frozen=True)
class IssueGroup:
    id: int
    title: str
    source: str
    members: tuple[Member, ...]


@dataclass(frozen=True)
class Preview:
    issues: tuple[IssueGroup, ...]
    total: int
    issue_count: int
    page: int

    @property
    def pages(self) -> int:
        return (self.issue_count + PAGE_SIZE - 1) // PAGE_SIZE


async def _batch(db: AsyncSession, ids: list[int]) -> dict[int, tuple[str, tuple[Member, ...]]]:
    baselines = await load_metadata_baselines(db, MetadataEntityKind.ISSUE, set(ids))
    current = await read_appearances(db, ids)
    owners: dict[int, tuple[str, str]] = {}
    for iid, saved in baselines.items():
        snapshot = saved.snapshot
        origin = next((o for o in snapshot.origins if o.field == "characters"), None)
        if not origin or not origin.provider_managed or origin.user_override:
            continue
        source = origin.copied_from or origin.source
        if not source or source not in _SOURCES:
            continue
        if current.get((iid, "characters")) != accepted_appearances(snapshot).get("characters"):
            continue
        namespace = "gcd" if source == "gcd_local" else "locg"
        for ref in snapshot.identities:
            if ref.namespace == namespace:
                owners[iid] = source, ref.external_id
    if not owners:
        return {}

    # Scope a provider's claim to its exact issue. Other names or aliases can
    # warrant review, but cannot promote a supplemental appearance into the cast.
    person, credit, content = LibraryCharacter, ContentAppearance, IssueContent
    query = (
        appearances(include_supplemental=True)
        .where(Issue.id.in_(owners.keys()))
        .with_only_columns(
            Issue.id,
            person.source,
            person.name,
            person.external_id,
            credit.name,
            credit.alternate_name,
            credit.name_external_id,
            content.issue_external_id,
            content.content_kind,
            content.content_type,
            content.title,
        )
        .order_by(content.sequence_number, content.id, credit.position)
    )
    extras: dict[tuple[int, str, str], list[Entry]] = defaultdict(list)
    main: set[tuple[int, str, str]] = set()
    possible: set[tuple[int, str]] = set()
    for (
        iid,
        src,
        primary,
        key,
        name,
        alias,
        name_id,
        external,
        kind,
        label,
        title,
    ) in await db.execute(query):
        labels = {normalized(n) for n in (primary, name) if n}
        if src == "locg" and name:
            labels.update(normalized(f"{name} ({q})") for q in (alias, f"LOCG #{key}") if q)
        keys = {(iid, "name", n) for n in labels}
        if src == "gcd_local" and name_id:
            keys.add((iid, "id", name_id))
        if kind == "story" or external is None:
            possible.update((iid, n) for n in labels)
            if alias:
                possible.add((iid, normalized(alias)))
            if (src, external) == owners[iid]:
                main.update(keys)
        elif (src, external) == owners[iid] and kind in ("preview", "supplement"):
            classify = locg_kind if src == "locg" else gcd_kind
            if classify(label) == kind:
                for token in keys:
                    extras[token].append(Entry(label, title))

    # Only recompute reviewed issues. A stale or undone decision needs review again.
    reviewed = await db.scalars(
        select(IssueAppearance.issue_id)
        .join(IssueCharacterDecision)
        .where(
            IssueAppearance.issue_id.in_(owners.keys()), IssueCharacterDecision.decision != "undone"
        )
        .distinct()
    )
    casts, _ = await character_memberships(db, reviewed.all())
    result = {}
    for iid, (provider, _) in owners.items():
        members = []
        for _, name, _, resource in current[iid, "characters"]:
            if iid in casts and casts[iid].members[name].state in ("confirmed", "local"):
                continue
            token = (iid, "id", resource) if resource else (iid, "name", normalized(name))
            if token not in main and token in extras:
                members.append(
                    Member(name, tuple(extras[token]), (iid, normalized(name)) in possible)
                )
        if members:
            result[iid] = _SOURCES[provider], tuple(members)
    return result


async def preview(db: AsyncSession, *, page: int = 1) -> Preview:
    """Page by issue so a character list is never split between pages."""
    candidates = (
        select(
            Issue.id, Series.title, Series.year_start, Issue.issue_number_text, Issue.issue_number
        )
        .join(Series, Series.id == Issue.series_id)
        .where(
            Issue.id.in_(
                select(IssueAppearance.issue_id).where(IssueAppearance.kind == "characters")
            ),
            Issue.id.in_(
                select(IssueContent.issue_id)
                .join(ContentAppearance)
                .where(
                    IssueContent.content_kind.in_(("preview", "supplement")),
                    ContentAppearance.kind == "characters",
                )
            ),
        )
        .order_by(Series.sort_title, Series.year_start, Series.id, Issue.issue_number, Issue.id)
    )
    start = (page - 1) * PAGE_SIZE
    issues = []
    total = count = 0
    for batch in batched(await db.execute(candidates), 200):
        found = await _batch(db, [row.id for row in batch])
        for iid, title, year, number_text, number in batch:
            if iid not in found:
                continue
            source, members = found[iid]
            if start <= count < start + PAGE_SIZE:
                label = f"{title} ({year})" if year else title
                label += f" #{number_text or format_issue_number(number)}"
                issues.append(IssueGroup(iid, label, source, members))
            count += 1
            total += len(members)
    return Preview(tuple(issues), total, count, page)

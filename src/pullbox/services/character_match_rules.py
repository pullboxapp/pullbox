"""Determine LOCG matches from verified main credits without writing provider data."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import CharacterMatch, ContentAppearance, Issue, Series
from pullbox.models import LibraryCharacter as Person
from pullbox.services.character_registry import appearances

type ProfileGroup = tuple[Person, ...]
type Pair = tuple[int, int]
type Decisions = dict[Pair, CharacterMatch]
MIN_SHARED_ISSUES = 2


@dataclass(frozen=True)
class SharedIssue:
    id: int
    series_id: int
    title: str
    number: str


def profile_universes(person: Person) -> list[tuple[str, str]]:
    raw = (person.relationships or {}).get("universes")
    if not isinstance(raw, list):
        return []
    return sorted(
        (str(item.get("id") or ""), str(item.get("name") or ""))
        for item in raw
        if isinstance(item, dict) and (item.get("id") or item.get("name"))
    )


def normalize(name: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold()))


@dataclass
class Roster:
    groups: dict[int, ProfileGroup] = field(default_factory=dict)
    issues: dict[int, SharedIssue] = field(default_factory=dict)
    credits: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    names: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    aliases: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    worlds: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    alternates: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    owners: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))

    def add_profiles(self, groups: dict[int, ProfileGroup]) -> None:
        self.groups = groups
        for person in {p.id: p for group in groups.values() for p in group}.values():
            key = person.id
            self.names[key].add(person.name)
            if person.alternate_name:
                self.alternates[key].add(person.alternate_name)
            self.aliases[key].update(person.aliases or [])
            self.worlds[key].update(name for _, name in profile_universes(person) if name)

    def labels(self, key: int) -> set[str]:
        return {
            normalize(n) for n in self.names[key] | self.aliases[key] | self.alternates[key]
        } - {""}

    def shared(self, left: int, group: ProfileGroup) -> set[int]:
        return self.credits[left] & set().union(*(self.credits[p.id] for p in group))


async def load_roster(db: AsyncSession, focus: set[str] | None = None) -> Roster:
    """Check rivals across the library; for a cast, load only relevant detailed credits."""
    roster = Roster()
    main = appearances(include_supplemental=False)
    issues = main.with_only_columns(Issue.id).where(Person.source == "locg")
    if focus is not None and (not focus or not await db.scalar(issues.limit(1))):
        return roster
    # An incarnation qualifier can warn about a competing identity but removing
    # it must never turn a qualified name into an exact match.
    credited = (
        main.with_only_columns(Person.id, ContentAppearance.name, ContentAppearance.alternate_name)
        .distinct()
        .subquery()
    )
    profiles = select(
        Person.id,
        Person.source,
        Person.name,
        Person.alternate_name,
        Person.aliases,
        credited.c.name,
        credited.c.alternate_name,
    ).join(credited, credited.c.id == Person.id)
    locg_names = set()
    for key, source, primary, alternate, aliases, name_on_story, alt_on_story in await db.execute(
        profiles
    ):
        if source == "locg":
            locg_names.add(normalize(primary))
        for raw in {primary, alternate, name_on_story, alt_on_story, *(aliases or [])}:
            if not raw:
                continue
            for value in {raw, re.sub(r"\s*\([^()]*\)\s*$", "", raw)}:
                if token := normalize(value):
                    roster.owners[token].add(key)

    world = aliased(ContentAppearance)
    query = (
        main.join(Series, Series.id == Issue.series_id)
        .outerjoin(
            world,
            and_(
                world.content_id == ContentAppearance.content_id,
                world.kind == "universes",
                world.resource_external_id == Person.universe_id,
            ),
        )
        .where(Issue.id.in_(issues))
        .with_only_columns(
            Person.id,
            Issue.id,
            Series.id,
            Series.title,
            Issue.issue_number_text,
            Issue.issue_number,
            ContentAppearance.name,
            ContentAppearance.alternate_name,
            world.name,
        )
        .distinct()
    )
    # The full review needs possible aliases too. A cast lookup only needs
    # primary-name candidates and their declared provider groups.
    if focus is None:
        batches = [query]
    else:
        ids = {i for n in focus & locg_names for i in roster.owners[n]}
        batches = [query.where(Person.id.in_(chunk)) for chunk in batched(sorted(ids), 400)]
    for batch in batches:
        for cid, iid, sid, title, label, num, name, alt, universe in await db.execute(batch):
            roster.issues[iid] = SharedIssue(iid, sid, title, label or format_issue_number(num))
            roster.credits[cid].add(iid)
            if name:
                roster.names[cid].add(name)
            if alt:
                roster.alternates[cid].add(alt)
            if universe:
                roster.worlds[cid].add(universe)
    return roster


@dataclass(frozen=True)
class Candidate:
    locg: Person
    target: ProfileGroup
    reason: str

    @property
    def automatic(self) -> bool:
        return not self.reason


def _reason(roster: Roster, locg: Person, group: ProfileGroup, manual_only: set[int]) -> str:
    key = locg.id
    label = normalize(locg.name)
    ids = {key, *(p.id for p in group)}
    if key in manual_only:
        return "This character has a prior decision. Confirm this match separately."
    if not label or any(normalize(p.name) != label for p in group):
        return "Primary names differ. Check the credited names and aliases."
    if any(roster.owners[n] - ids for i in ids for n in roster.labels(i)):
        return "Another character has a matching name or alias."
    alternates = {normalize(a) for i in ids for a in roster.alternates[i] if normalize(a)}
    if len(alternates) > 1:
        return "Alternate names differ."
    worlds = [
        {normalize(n.split(": ")[-1]) for n in roster.worlds[i]} for i in ids if roster.worlds[i]
    ]
    if worlds and not set.intersection(*worlds):
        return "The reported universes differ. Check the incarnation."
    if not any(len(roster.credits[key] & roster.credits[p.id]) >= MIN_SHARED_ISSUES for p in group):
        return "Fewer than two shared issues with the same provider."
    return ""


def candidates(roster: Roster, saved: Decisions) -> dict[Pair, Candidate]:
    confirmed = set()
    occupied: dict[int, set[str]] = defaultdict(set)
    by_anchor = {group[0].id: group for group in roster.groups.values()}
    for (left, right), record in saved.items():
        if record.decision == "confirmed":
            confirmed.add(right)
            occupied[left].add(record.target_source)
            # A reviewed Metron identity can already include verified CV/GCD IDs.
            occupied[left].update(p.source for p in by_anchor.get(right, ()))
    rejected = {pair for pair, r in saved.items() if r.decision == "rejected"}
    # An explicit decision takes precedence even if a later provider refresh
    # changes the anchor of the group the operator reviewed.
    manual_only = {left for left, _ in saved}
    by_credit: dict[tuple[int, str], set[int]] = defaultdict(set)
    for cid, group in roster.groups.items():
        if group[0].source != "locg":
            for label in roster.labels(cid):
                for iid in roster.credits[cid]:
                    by_credit[iid, label].add(cid)
    result = {}
    for cid, (locg, *_) in roster.groups.items():
        if locg.source != "locg":
            continue
        peers = {
            peer
            for label in roster.labels(cid)
            for iid in roster.credits[cid]
            for peer in by_credit.get((iid, label), ())
        }
        for peer in sorted(peers):
            group = roster.groups[peer]
            pair = (cid, group[0].id)
            if pair in result or any(
                p.id in confirmed or p.source in occupied[cid] or (cid, p.id) in rejected
                for p in group
            ):
                continue
            reason = _reason(roster, locg, group, manual_only)
            if pair in saved:
                reason = "Previously undone. Confirm manually to link."
            result[pair] = Candidate(locg, group, reason)
    return result

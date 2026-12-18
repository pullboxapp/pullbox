"""Resolve explicit provider links and local LOCG matches without altering credits."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.featured_names import resource_id
from pullbox.models import CharacterMatch, Issue
from pullbox.models import LibraryCharacter as Person
from pullbox.services import character_match_rules as rules
from pullbox.services.character_match_rules import ProfileGroup as ProfileGroup
from pullbox.services.character_registry import appearances

_FIELDS = {"comicvine_api": "cv_id", "gcd_local": "gcd_id"}


@dataclass(frozen=True)
class CharacterRef:
    id: int
    source: str
    external_id: str
    name: str
    universe_id: str | None

    @classmethod
    def of(cls, person: Person) -> "CharacterRef":
        return cls(
            person.id, person.source, person.external_id, person.name, person.universe_id or None
        )


@dataclass(frozen=True)
class IdentityLink:
    metron: CharacterRef
    field: str
    target: CharacterRef


def _claims(person: Person) -> dict[str, str]:
    if (
        person.source != "metron_api"
        or not person.checked_at
        or not isinstance(person.relationships, dict)
    ):
        return {}
    # Only the normalized top-level IDs on a checked profile are assertions.
    return {
        source: key
        for source, field in _FIELDS.items()
        if isinstance((key := person.relationships.get(field)), str) and resource_id(key)
    }


async def provider_groups(db: AsyncSession, ids: set[int]) -> dict[int, ProfileGroup]:
    """Resolve in batches, retaining singletons and checking ambiguity library-wide."""
    result: dict[int, ProfileGroup] = {}
    for chunk in batched(sorted(ids), 150):
        result.update(await _resolve(db, chunk))
    return result


async def match_evidence(
    db: AsyncSession, focus: set[str] | None = None
) -> tuple[rules.Roster, rules.Decisions, dict[rules.Pair, rules.Candidate]]:
    roster = await rules.load_roster(db, focus)
    if focus is not None and not roster.credits:
        return roster, {}, {}
    roster.add_profiles(await provider_groups(db, set(roster.credits)))
    saved = {
        (r.locg_id, r.target_id): r
        for r in await db.scalars(select(CharacterMatch).execution_options(populate_existing=True))
    }
    return roster, saved, rules.candidates(roster, saved)


def scope_key(locg: Person, target: ProfileGroup) -> str:
    # A profile refresh must not extend a manual decision to new IDs or incarnations.
    keys = [
        (p.id, p.source, p.external_id, p.universe_id, *rules.profile_universes(p))
        for p in (locg, *target)
    ]
    return hashlib.sha256(json.dumps(keys).encode()).hexdigest()


async def profile_groups(db: AsyncSession, ids: set[int]) -> dict[int, ProfileGroup]:
    groups, _ = await resolve_profiles(db, ids)
    return groups


async def resolve_profiles(
    db: AsyncSession, ids: set[int]
) -> tuple[dict[int, ProfileGroup], set[int]]:
    """Derive automatic matches from current evidence; only operator decisions persist."""
    groups = await manual_groups(db, ids)
    focus = {rules.normalize(p.name) for group in groups.values() for p in group}
    _, _, candidates = await match_evidence(db, focus)
    automatic = set()
    for item in candidates.values():
        if not item.automatic:
            continue
        combined = (*item.target, item.locg)
        for person in combined:
            if person.id in groups:
                groups[person.id] = combined
                automatic.add(person.id)
    return groups, automatic


async def manual_groups(db: AsyncSession, ids: set[int]) -> dict[int, ProfileGroup]:
    groups = await provider_groups(db, ids)
    anchors = {g[0].id for g in groups.values()}
    decisions: list[CharacterMatch] = []
    for batch in batched(sorted(anchors), 400):
        # A reverse lookup via a provider needs every decision for its LOCG identity.
        related = select(CharacterMatch.locg_id).where(
            CharacterMatch.target_id.in_(batch), CharacterMatch.decision == "confirmed"
        )
        decisions.extend(
            await db.scalars(
                select(CharacterMatch).where(
                    CharacterMatch.decision == "confirmed",
                    or_(
                        CharacterMatch.locg_id.in_(batch),
                        CharacterMatch.locg_id.in_(related),
                    ),
                )
            )
        )
    if not decisions:
        return groups
    pairs = {(d.locg_id, d.target_id): d.scope_key for d in decisions}
    required = {key for pair in pairs for key in pair}
    evidence = dict(groups)
    evidence.update(await provider_groups(db, required - groups.keys()))
    # Require a shared verified main issue even when a preview credit survives.
    issues: dict[int, set[int]] = defaultdict(set)
    members = {p.id for key in required for p in evidence.get(key, ())}
    for chunk in batched(sorted(members), 400):
        query = appearances(include_supplemental=False).with_only_columns(Person.id, Issue.id)
        for cid, iid in await db.execute(query.where(Person.id.in_(chunk)).distinct()):
            issues[cid].add(iid)
    matched: dict[int, list[Person]] = defaultdict(list)
    for (left, right), stamp in pairs.items():
        locg = evidence.get(left)
        target = evidence.get(right)
        if not locg or not target or locg[0].source != "locg" or target[0].source == "locg":
            continue
        if stamp != scope_key(locg[0], target) or not any(
            issues[left] & issues[p.id] for p in target
        ):
            continue
        matched[left].extend(target)
    for left, profiles in matched.items():
        profiles.sort(key=lambda p: (p.source != "metron_api", p.source, p.id))
        combined = (*profiles, evidence[left][0])
        for person in combined:
            if person.id in groups:
                groups[person.id] = combined
    return groups


async def _resolve(db: AsyncSession, ids: tuple[int, ...]) -> dict[int, ProfileGroup]:
    profile = aliased(Person)
    active = (
        appearances(include_supplemental=True)
        .where(Person.id == profile.id)
        .correlate(profile)
        .exists()
    )
    people = select(profile).where(active).execution_options(populate_existing=True)
    requested = (await db.scalars(people.where(profile.id.in_(ids)))).all()
    result: dict[int, ProfileGroup] = {p.id: (p,) for p in requested}
    anchors = {p.id: p for p in requested if _claims(p)}
    checked = people.where(profile.source == "metron_api", profile.checked_at.is_not(None))

    # A target alone can be credited on this issue. Find its unique Metron
    # owner even if the owner only appears elsewhere in the library.
    reverse = []
    for source, field in _FIELDS.items():
        keys = [p.external_id for p in requested if p.source == source]
        if keys:
            key = profile.relationships[field].as_string()
            owners = (
                checked.with_only_columns(func.min(profile.id))
                .where(key.in_(keys))
                .group_by(key)
                .having(func.count() == 1)
            )
            reverse.append(profile.id.in_(owners))
    if reverse:
        for person in await db.scalars(checked.where(or_(*reverse))):
            anchors[person.id] = person
    if not anchors:
        return result

    by_anchor: dict[int, list[Person]] = defaultdict(list)
    for source, field in _FIELDS.items():
        claims = {p.id: _claims(p)[source] for p in anchors.values() if source in _claims(p)}
        if not claims:
            continue
        # Check both directions independently. A disputed CV claim must not
        # suppress a sound GCD link, or choose between universe incarnations.
        key = profile.relationships[field].as_string()
        unique_owners = (
            checked.with_only_columns(key, func.min(profile.id))
            .where(key.in_(set(claims.values())))
            .group_by(key)
            .having(func.count() == 1)
        )
        owners_by_key = {
            k: cid for k, cid in await db.execute(unique_owners) if claims.get(cid) == k
        }
        if not owners_by_key:
            continue
        unique = (
            select(func.min(profile.id))
            .where(active, profile.source == source, profile.external_id.in_(list(owners_by_key)))
            .group_by(profile.external_id)
            .having(func.count() == 1)
        )
        targets = await db.scalars(
            select(Person).where(Person.id.in_(unique)).execution_options(populate_existing=True)
        )
        for target in targets:
            by_anchor[owners_by_key[target.external_id]].append(target)

    for cid, targets_for_anchor in by_anchor.items():
        group = (anchors[cid], *targets_for_anchor)
        for person in group:
            if person.id in result:
                result[person.id] = group
    return result


async def links_for(db: AsyncSession, group: ProfileGroup) -> list[IdentityLink]:
    if len(group) < 2 or group[0].source != "metron_api":
        return []
    if group[-1].source == "locg":
        # Reviewed profiles can share an external ID with another incarnation.
        # Report only the unambiguous assertions from the original provider group.
        anchor = group[0].id
        group = (await provider_groups(db, {anchor})).get(anchor, ())
    return [
        IdentityLink(CharacterRef.of(group[0]), _FIELDS[target.source], CharacterRef.of(target))
        for target in group[1:]
        if target.source in _FIELDS
    ]


async def identity_links(db: AsyncSession, cid: int) -> list[IdentityLink]:
    """Return one unambiguous Metron group, never a traversal of aliases or names."""
    groups = await provider_groups(db, {cid})
    return await links_for(db, groups.get(cid, ()))

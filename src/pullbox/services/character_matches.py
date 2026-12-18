"""Local review of automatic and explicitly confirmed LOCG matches."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.models import CharacterMatch, Series
from pullbox.models import LibraryCharacter as Person
from pullbox.services.character_links import (
    ProfileGroup,
    manual_groups,
    match_evidence,
    scope_key,
)
from pullbox.services.character_match_rules import Decisions, Roster, SharedIssue, normalize
from pullbox.services.metadata_enrichment import PAGE_SIZE
from pullbox.services.metadata_writer_identity import metadata_write_scope

type View = Literal["suggested", "confirmed", "rejected"]
type Action = Literal["confirm", "reject", "undo"]
LABELS = {"metron_api": "Metron", "gcd_local": "GCD", "comicvine_api": "Comic Vine", "locg": "LOCG"}


@dataclass
class Review:
    locg: Person
    target: ProfileGroup
    world: str
    other_worlds: list[str]
    shared: list[SharedIssue]
    alias: bool
    inactive: bool
    automatic: bool
    reason: str
    state: str
    token: str = ""


@dataclass
class ReviewGroup:
    locg: Person
    world: str
    rows: list[Review]
    stamp: str = ""


@dataclass
class Preview:
    title: str
    groups: list[ReviewGroup]
    counts: dict[str, int]
    pages: int
    view: View

    @property
    def items(self) -> list[Review]:
        return [row for group in self.groups for row in group.rows if row.state == self.view]


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="character-match-v1")


def _snapshot(item: Review, roster: Roster, saved: Decisions) -> list[object]:
    record = saved.get((item.locg.id, item.target[0].id))
    return [
        scope_key(item.locg, item.target),
        item.state,
        item.inactive,
        item.world,
        item.other_worlds,
        item.automatic,
        item.reason,
        [
            (p.name, p.alternate_name, sorted(roster.labels(p.id)))
            for p in (item.locg, *item.target)
        ],
        [(i.id, i.series_id, i.title, i.number) for i in item.shared],
        record.revision if record else 0,
    ]


def _group_reviews(
    rows: dict[int, list[Review]], view: View
) -> tuple[list[ReviewGroup], dict[str, int]]:
    counts = {"suggested": 0, "confirmed": 0, "rejected": 0}
    groups = []
    for entries in rows.values():
        states = {entry.state for entry in entries}
        for state in states:
            counts[state] += 1
        if view in states:
            entries.sort(key=lambda row: (-len(row.shared), row.target[0].source, row.target[0].id))
            groups.append(ReviewGroup(entries[0].locg, entries[0].world, entries))
    # Keep the card in place while another provider still needs a decision.
    groups.sort(key=lambda g: (-len(g.rows[0].shared), g.locg.name.casefold(), g.locg.id))
    return groups, counts


async def preview(
    db: AsyncSession, series_id: int | None, owner: int, page: int = 1, *, view: View = "suggested"
) -> Preview:
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title + (f" ({series.year_start})" if series.year_start else "")
    roster, saved, candidates = await match_evidence(db)
    confirmed = {i for pair, r in saved.items() if r.decision == "confirmed" for i in pair}
    current = await manual_groups(db, confirmed)
    required = {i for pair, r in saved.items() if r.decision != "undone" for i in pair}
    # Even after evidence goes stale the operator can undo the decision.
    people = {p.id: p for g in roster.groups.values() for p in g}
    for batch in batched(sorted(required - people.keys()), 400):
        people.update(
            (p.id, p) for p in await db.scalars(select(Person).where(Person.id.in_(batch)))
        )
    pairs = {pair: candidate.target for pair, candidate in candidates.items()}
    # The Metron anchor may only be credited elsewhere, while its linked
    # Comic Vine or GCD profile supplies the shared appearances here.
    by_anchor = {group[0].id: group for group in roster.groups.values()}
    for pair, decision in saved.items():
        if decision.decision != "undone":
            right = pair[1]
            pairs[pair] = by_anchor.get(right, (people[right],))
    rows: dict[int, list[Review]] = defaultdict(list)
    for (left, right), target in pairs.items():
        locg = people[left]
        record = saved.get((left, right))
        candidate = candidates.get((left, right))
        automatic = bool(candidate and candidate.automatic)
        state = "confirmed" if automatic else "suggested"
        if record and record.decision != "undone":
            state = record.decision
        common = roster.shared(left, target)
        shared = [roster.issues[iid] for iid in sorted(common)]
        if series_id is not None and not any(i.series_id == series_id for i in shared):
            continue
        names = {normalize(n) for p in target for n in roster.names[p.id]}
        item = Review(
            locg,
            target,
            ", ".join(sorted(roster.worlds[left])),
            sorted({w for p in target for w in roster.worlds[p.id]}),
            shared,
            normalize(locg.name) not in names,
            state == "confirmed"
            and not automatic
            and not any(p.id == right for p in current.get(left, ())),
            automatic,
            candidate.reason if candidate else "",
            state,
        )
        rows[left].append(item)
    groups, counts = _group_reviews(rows, view)
    pages = (len(groups) + PAGE_SIZE - 1) // PAGE_SIZE
    visible = groups[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    signer = _signer()
    for group in visible:
        # Bind a decision to the exact set of alternatives the operator reviewed.
        evidence = [_snapshot(row, roster, saved) for row in group.rows]
        group.stamp = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
        for item in group.rows:
            item.token = signer.dumps(
                [owner, series_id, page, view, group.locg.id, item.target[0].id, group.stamp]
            )
    return Preview(title, visible, counts, pages, view)


async def decide(
    db: AsyncSession, owner: int, token: str, action: Action
) -> tuple[int | None, int, View]:
    try:
        actor, sid, page, view, left, right, stamp = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid review") from exc
    if actor != owner or action not in ("confirm", "reject", "undo"):
        raise ValueError("Invalid decision")
    async with metadata_write_scope(db):
        await db.execute(
            select(Person.id)
            .where(Person.id.in_((left, right)))
            .order_by(Person.id)
            .with_for_update()
        )
        plan = await preview(db, sid, owner, page, view=view)
        item = next(
            (
                r
                for group in plan.groups
                if group.stamp == stamp and group.locg.id == left
                for r in group.rows
                if r.target[0].id == right
            ),
            None,
        )
        if not item:
            raise ValueError("Review changed")
        if (item.state == "suggested") == (action == "undo"):
            raise ValueError("Invalid decision")
        record = await db.scalar(
            select(CharacterMatch).where(
                CharacterMatch.locg_id == left, CharacterMatch.target_id == right
            )
        )
        if not record:
            record = CharacterMatch(
                locg_id=left,
                target_id=right,
                target_source=item.target[0].source,
                revision=0,
            )
            db.add(record)
        record.decision = {"confirm": "confirmed", "reject": "rejected", "undo": "undone"}[action]
        record.revision += 1
        record.scope_key = scope_key(item.locg, item.target)
        await db.flush()
        if page > 1:
            page = max(1, min(page, (await preview(db, sid, owner, view=view)).pages))
    return sid, page, view

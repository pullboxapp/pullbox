"""Review and undo creator associations without modifying provider observations."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select

from pullbox.core.config_resolver import get_application_secret
from pullbox.models import CreatorMatch, CreatorProfile, Series
from pullbox.services import cover_resolver, creator_links
from pullbox.services.character_lifecycle import creator_stem
from pullbox.services.creator_match_rules import Group, IssueRef, Roster, key
from pullbox.services.metadata_enrichment import PAGE_SIZE
from pullbox.services.metadata_writer_identity import metadata_write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.character_matches import Action, View


@dataclass
class Shared:
    issue: IssueRef
    roles: str


@dataclass
class Row:
    link: creator_links.Link
    shared: list[Shared]
    stamp: str
    token: str = ""


@dataclass
class Card:
    people: Group
    rows: list[Row] = field(default_factory=list)


@dataclass
class Preview:
    title: str
    groups: list[Card]
    counts: dict[str, int]
    pages: int
    portraits: set[int] = field(default_factory=set)


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="creator-match-v1")


def _row(link: creator_links.Link, roster: Roster) -> Row:
    left = roster.billing(link.anchor)
    right = roster.billing(link.target)
    shared = []
    digest = hashlib.sha256()
    record = link.saved
    digest.update(
        repr(
            (
                link.anchor,
                link.target,
                link.state,
                link.reason,
                link.blocked,
                record.revision if record else None,
            )
        ).encode()
    )
    for iid in sorted(left.keys() & right.keys()):
        ref = roster.issues[iid]
        a = ", ".join(sorted({credit.label for credit in left[iid]}))
        b = ", ".join(sorted({credit.label for credit in right[iid]}))
        shared.append(Shared(ref, a if a == b else f"{a} / {b}"))
        digest.update(
            repr(
                (
                    ref,
                    [
                        (p.id, sorted(roster.credits[p.id].get(iid, ())))
                        for p in link.anchor + link.target
                    ],
                )
            ).encode()
        )
    return Row(link, shared, digest.hexdigest())


async def preview(
    db: AsyncSession,
    series_id: int | None,
    owner: int,
    page: int = 1,
    *,
    view: View = "suggested",
    images: bool = True,
) -> Preview:
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title + (f" ({series.year_start})" if series.year_start else "")
    roster = await creator_links.evidence(db)
    cards: dict[int, Card] = {}
    for edge in creator_links.links(roster):
        row = _row(edge, roster)
        if series_id is not None and not any(s.issue.series_id == series_id for s in row.shared):
            continue
        cards.setdefault(edge.anchor[0].id, Card(edge.anchor)).rows.append(row)
    counts = {"suggested": 0, "confirmed": 0, "rejected": 0}
    groups = []
    for card in cards.values():
        states = {row.link.state for row in card.rows}
        for state in states:
            counts[state] += 1
        if view in states:
            groups.append(card)
    groups.sort(
        key=lambda g: (
            -max(len(r.shared) for r in g.rows),
            g.people[0].name.casefold(),
            g.people[0].id,
        )
    )
    visible = groups[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    plan = Preview(title, visible, counts, (len(groups) + PAGE_SIZE - 1) // PAGE_SIZE)
    signer = _signer()
    for card in visible:
        fingerprint = hashlib.sha256("".join(row.stamp for row in card.rows).encode()).hexdigest()
        for row in card.rows:
            row.stamp = fingerprint
            row.token = signer.dumps(
                [
                    owner,
                    series_id,
                    page,
                    view,
                    card.people[0].id,
                    row.link.target[0].id,
                    fingerprint,
                ]
            )
    if visible and images:
        folder = await cover_resolver.resolve_covers_dir(db) / "creators"
        paths = {
            p.id: folder / (creator_stem(p.namespace, p.external_id) + ".jpg")
            for c in visible
            for row in c.rows
            for p in c.people + row.link.target
            if p.namespace in ("locg", "metron")
        }
        plan.portraits = await asyncio.to_thread(
            lambda: {pid for pid, path in paths.items() if path.is_file()}
        )
    return plan


async def decide(
    db: AsyncSession, owner: int, token: str, action: Action
) -> tuple[int | None, int, View]:
    try:
        actor, sid, page, view, left, right, stamp = _signer().loads(token, max_age=900)
    except (BadSignature, ValueError) as exc:
        raise ValueError("Invalid review") from exc
    if actor != owner or action not in ("confirm", "reject", "undo"):
        raise ValueError("Invalid decision")
    async with metadata_write_scope(db):
        await db.execute(
            select(CreatorProfile.id)
            .where(CreatorProfile.id.in_((left, right)))
            .order_by(CreatorProfile.id)
            .with_for_update()
        )
        plan = await preview(db, sid, owner, page, view=view, images=False)
        link = next(
            (
                row.link
                for c in plan.groups
                if c.people[0].id == left
                for row in c.rows
                if row.link.target[0].id == right and row.stamp == stamp
            ),
            None,
        )
        if (
            not link
            or (link.state == "suggested") == (action == "undo")
            or (action == "confirm" and link.blocked)
        ):
            raise ValueError("Invalid or stale decision")
        record = link.saved
        if not record:
            record = CreatorMatch(anchor_id=left, target_id=right, revision=0)
            db.add(record)
        record.scope_key = key(link.anchor, link.target)
        record.decision = {"confirm": "confirmed", "reject": "rejected", "undo": "undone"}[action]
        record.revision += 1
        await db.flush()
        if page > 1:
            page = max(1, min(page, (await preview(db, sid, owner, view=view, images=False)).pages))
    return sid, page, view

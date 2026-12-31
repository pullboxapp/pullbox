"""Versioned Core projection for the original backfill and transaction-local updates.

This schema is also used by revision d15a890ba123. Keep its input columns stable.
The owner rows retain their exact alias, name-detail ID, designation and position.
"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection


def _table(name: str, fields: str) -> sa.Table:
    return sa.Table(
        name,
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        *(
            sa.Column(
                k,
                sa.Integer
                if k
                in {
                    "issue_id",
                    "position",
                    "content_id",
                    "appearance_id",
                    "subject_id",
                    "content_appearance_id",
                    "character_team_id",
                }
                or (name == "subject_memberships" and k == "universe_id")
                else sa.String,
            )
            for k in fields.split()
        ),
    )


_subject = _table(
    "library_subjects", "kind source external_id universe_id name designation disambiguation"
)
_owner = _table(
    "subject_memberships",
    "subject_id appearance_id universe_id content_appearance_id character_team_id",
)
_appearance = _table("issue_appearances", "issue_id kind name source resource_id")
_world = _table("issue_universes", "issue_id position name designation")
_content = _table("issue_contents", "issue_id source")
_credit = _table(
    "content_appearances",
    "content_id kind name resource_external_id name_external_id universe_external_id "
    "designation disambiguation",
)
_team = _table("character_teams", "appearance_id external_id name universe_id")

type Identity = tuple[str, str, str, str]
type Saved = dict[tuple[int, str, str, str | None], int]
type Worlds = dict[tuple[int, int], tuple[str, str]]


@dataclass(frozen=True)
class _Entry:
    owner: str
    row: int
    identity: Identity | None
    name: str
    designation: str | None = None
    disambiguation: str | None = None
    retained: int | None = None

    def fields(self) -> dict[str, Any]:
        kind, source, rid, world = self.identity or (
            "universes" if self.owner == "universe_id" else self.local_kind,
            "",
            "",
            "",
        )
        return dict(
            kind=kind,
            source=source or None,
            external_id=rid or None,
            universe_id=world,
            name=self.name,
            designation=self.designation,
            disambiguation=self.disambiguation,
        )

    local_kind: str = ""


def _store(db: Connection, entries: list[_Entry]) -> None:
    s = _subject.c
    by_key: dict[Identity, dict[str, Any]] = {}
    for entry in entries:
        if entry.identity:
            by_key.setdefault(entry.identity, entry.fields())
    found: dict[Identity, int] = {}
    native_insert = sqlite_insert if db.dialect.name == "sqlite" else pg_insert
    for keys in batched(by_key, 100):
        db.execute(
            native_insert(_subject).values([by_key[k] for k in keys]).on_conflict_do_nothing()
        )
        cols = (s.kind, s.source, s.external_id, s.universe_id)
        for kind, source, rid, world, sid in db.execute(
            sa.select(*cols, s.id).where(sa.tuple_(*cols).in_(keys))
        ):
            found[kind, source, rid, world] = sid
    local = [e.fields() for e in entries if not e.identity and not e.retained]
    ids = iter(
        db.scalars(_subject.insert().returning(s.id, sort_by_parameter_order=True), local).all()
        if local
        else []
    )
    links: dict[str, list[dict[str, int]]] = defaultdict(list)
    for entry in entries:
        sid = found[entry.identity] if entry.identity else entry.retained or next(ids)
        links[entry.owner].append({entry.owner: entry.row, "subject_id": sid})
    for rows in links.values():
        db.execute(_owner.insert(), rows)


def index_subjects(
    db: Connection,
    issues: tuple[int, ...],
    *,
    content: bool = True,
    retained: Saved | None = None,
    worlds: Worlds | None = None,
) -> None:
    """Index missing edges only; never infer an identity from the display name."""
    a, u, c, x, t, link_cols = (_appearance.c, _world.c, _content.c, _credit.c, _team.c, _owner.c)
    entries: list[_Entry] = []
    # A GCD issue references a group NAME, while a story identifies the GROUP.
    # Only a unique mapping of that exact key on this issue can bridge them.
    groups: dict[tuple[int, str], set[Identity]] = defaultdict(set)
    roster = db.execute(
        sa.select(
            a.id,
            a.issue_id,
            a.kind,
            a.name,
            a.source,
            a.resource_id,
            link_cols.id,
            _subject.c.source,
        )
        .select_from(
            _appearance.outerjoin(_owner, a.id == link_cols.appearance_id).outerjoin(
                _subject, _subject.c.id == link_cols.subject_id
            )
        )
        .where(
            a.issue_id.in_(issues),
            a.kind.in_(("teams", "locations")),
            sa.or_(link_cols.id.is_(None), _subject.c.source == "gcd_group_name"),
        )
    ).all()
    evidence = _credit.join(_content, x.content_id == c.id)
    if content or any(r.source == "gcd_local" for r in roster):
        for row in db.execute(
            sa.select(_credit, c.source, c.issue_id, link_cols.id.label("linked"))
            .select_from(evidence.outerjoin(_owner, x.id == link_cols.content_appearance_id))
            .where(c.issue_id.in_(issues), x.kind.in_(("teams", "locations", "universes")))
            .order_by(x.id)
        ):
            key = (row.kind, row.source, row.resource_external_id, row.universe_external_id or "")
            if row.source == "gcd_local" and row.kind == "teams" and row.name_external_id:
                groups[row.issue_id, row.name_external_id].add(key)
            if row.linked is None:
                entries.append(
                    _Entry(
                        "content_appearance_id",
                        row.id,
                        key,
                        row.name,
                        row.designation,
                        row.disambiguation,
                    )
                )
    if content:
        for row in db.execute(
            sa.select(_team, c.source)
            .select_from(
                _team.join(evidence, t.appearance_id == x.id).outerjoin(
                    _owner, t.id == link_cols.character_team_id
                )
            )
            .where(c.issue_id.in_(issues), link_cols.id.is_(None))
            .order_by(t.id)
        ):
            entries.append(
                _Entry(
                    "character_team_id",
                    row.id,
                    ("teams", row.source, row.external_id, row.universe_id or ""),
                    row.name,
                )
            )
    for aid, iid, kind, name, source, rid, link, _ in roster:
        identity = None
        if source == "gcd_local" and kind == "teams":
            options = groups[iid, rid]
            if len(options) == 1:
                identity = next(iter(options))
                if link:
                    db.execute(_owner.delete().where(link_cols.id == link))
            elif link:
                continue
            else:
                identity = (kind, "gcd_group_name", rid, "")
        elif source and rid:
            identity = (kind, source, rid, "")
        entries.append(
            _Entry(
                "appearance_id",
                aid,
                identity,
                name,
                retained=(retained or {}).get((iid, kind, name, None)),
                local_kind=kind,
            )
        )
    for uid, iid, pos, name, z in db.execute(
        sa.select(u.id, u.issue_id, u.position, u.name, u.designation)
        .select_from(_world.outerjoin(_owner, u.id == link_cols.universe_id))
        .where(u.issue_id.in_(issues), link_cols.id.is_(None))
    ):
        ref = (worlds or {}).get((iid, pos))
        identity = ("universes", *ref, "") if ref else None
        entries.append(
            _Entry(
                "universe_id",
                uid,
                identity,
                name,
                z,
                retained=(retained or {}).get((iid, "universes", name, z)),
            )
        )
    _store(db, entries)

"""Issue-local cast decisions. Provider profiles and story credits are never edited here."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.models import Issue, IssueAppearance, IssueCharacterDecision
from pullbox.schemas.issue_characters import CharacterAssignments, CharacterOption, CharacterOptions
from pullbox.services import character_registry
from pullbox.services.character_presentation import universe_names
from pullbox.services.identity_names import close_spelling, normalized, parts
from pullbox.services.issue_creator_links import fingerprint
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.relationship_projection import Cast, Membership, character_memberships

_LABELS = {
    "metron_api": "Metron",
    "comicvine_api": "Comic Vine",
    "locg": "LOCG",
    "gcd_local": "GCD Local",
}
type Changes = dict[str, tuple[int | Literal["auto"] | None, str | None]]


async def _inspect(db: AsyncSession, iid: int) -> tuple[CharacterOptions, Cast]:
    casts, groups = await character_memberships(db, [iid])
    cast = casts[iid]
    aliases: dict[int, set[str]] = defaultdict(set)
    roles: dict[int, set[str]] = defaultdict(set)
    for credit in await character_registry.cast(db, iid):
        aliases[credit.id].update(
            n for n in (credit.name, credit.alternate_name, credit.disambiguation) if n
        )
        if credit.role:
            roles[credit.id].add(credit.role)
    profiles = []
    worlds = await universe_names(
        db, [p for pid in cast.direct if pid in groups for p in groups[pid] if p.id == pid]
    )
    for pid in sorted(cast.direct):
        if pid not in groups:
            continue
        group = groups[pid]
        person = next(p for p in group if p.id == pid)
        aliases[pid].update(person.aliases or ())
        if person.alternate_name:
            aliases[pid].add(person.alternate_name)
        label = f"{_LABELS[person.source]} #{person.external_id}"
        worlds_label = ", ".join(dict.fromkeys(w for w in worlds.get(pid, []) if w))
        if worlds_label:
            label += f" / {worlds_label}"
        if person.universe_id:
            label += f" / Universe #{person.universe_id}"
        profiles.append(
            CharacterOption(
                id=pid,
                group=group[0].id,
                name=person.name,
                label=label,
                aliases=tuple(sorted(aliases[pid] - {person.name})),
                roles=tuple(sorted(roles[pid])),
            )
        )
    profiles.sort(key=lambda p: (normalized(p.name), p.label, p.id))
    revision = fingerprint(
        (
            iid,
            profiles,
            sorted(cast.direct.items()),
            tuple(cast.members.values()),
            cast.policy.source,
        )
    )
    return CharacterOptions(
        revision=revision,
        profiles=tuple(profiles),
        assigned={
            n: m.profile for n, m in cast.members.items() if m.state in ("confirmed", "local")
        },
        automatic={n: m.automatic for n, m in cast.members.items() if m.automatic is not None},
        stale=tuple(n for n, m in cast.members.items() if m.state == "stale"),
        identified=tuple(n for n, m in cast.members.items() if m.resource),
    ), cast


async def options(db: AsyncSession, iid: int) -> CharacterOptions:
    return (await _inspect(db, iid))[0]


def _validate(
    view: CharacterOptions, cast: Cast, names: tuple[str, ...], selection: CharacterAssignments
) -> Changes:
    if view.revision != selection.revision or cast.policy.unreadable:
        raise ValueError("Character evidence changed. Reopen the issue editor before saving.")
    if not selection.profiles.keys() <= set(names):
        raise ValueError("Choose a saved name for each character.")
    if len({normalized(n) for n in names}) != len(names):
        raise ValueError("Use each character name only once.")
    groups = {p.id: p.group for p in view.profiles}
    existing = dict(cast.saved)
    used: dict[int, str] = {}
    changes: Changes = {}
    for name in names:
        key = existing.get(name)
        if name in selection.profiles:
            pid = selection.profiles[name]
            if name in view.identified and pid != "auto":
                raise ValueError("This name already has a provider ID. Use a distinct name.")
            if isinstance(pid, int):
                if pid not in groups:
                    raise ValueError(
                        "Choose a verified character on this issue or keep the name local."
                    )
                key = groups[pid]
                changes[name] = (pid, cast.direct[pid])
            else:
                key = view.automatic.get(name) if pid == "auto" else None
                changes[name] = (pid, None)
        if key is not None:
            if key in used and (name in changes or used[key] in changes):
                raise ValueError("Use each character profile only once per issue.")
            used[key] = name
    return changes


async def validate(
    db: AsyncSession, iid: int, names: tuple[str, ...], selection: CharacterAssignments
) -> Changes:
    view, cast = await _inspect(db, iid)
    return _validate(view, cast, names, selection)


async def save(db: AsyncSession, iid: int, changes: Changes) -> None:
    """Apply only after the accepted name rows have been materialized."""
    if not changes:
        return
    a, d = IssueAppearance, IssueCharacterDecision
    rows = await db.execute(
        select(a.id, a.name, d)
        .outerjoin(d, d.appearance_id == a.id)
        .where(a.issue_id == iid, a.kind == "characters", a.name.in_(changes.keys()))
        .execution_options(populate_existing=True)
    )
    seen = set()
    for aid, name, record in rows:
        seen.add(name)
        choice, proof = changes[name]
        if not record:
            if choice == "auto":
                continue
            record = d(appearance_id=aid, revision=0)
            db.add(record)
        record.revision += 1
        record.profile_id = choice if isinstance(choice, int) else None
        record.decision = (
            "undone" if choice == "auto" else "local" if choice is None else "confirmed"
        )
        record.evidence_key = proof
    if seen != changes.keys():
        raise ValueError("The saved characters changed. Reopen the issue editor.")
    await db.flush()


@dataclass(frozen=True)
class Review:
    member: Membership
    options: tuple[CharacterOption, ...]
    token: str


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="issue-character-choice-v1")


def _review(view: CharacterOptions, cast: Cast, owner: int, iid: int, aid: int) -> Review:
    member = next((m for m in cast.members.values() if m.id == aid), None)
    if not member or member.resource or cast.policy.unreadable:
        raise ValueError("Character no longer available")
    # Similarity suggests a review, never an automatic attachment.
    name = normalized(parts(member.name)[0])
    taken = {p for n, p in cast.saved if n != member.name and p is not None}
    options = tuple(
        p
        for p in view.profiles
        if p.group not in taken
        and (
            member.profile == p.id
            or any(
                name == label or close_spelling(name, label)
                for label in map(normalized, (p.name, *p.aliases))
            )
        )
    )
    token = _signer().dumps([owner, iid, aid, view.revision])
    return Review(member, options, token)


async def preview(db: AsyncSession, owner: int, iid: int, aid: int) -> Review:
    return _review(*await _inspect(db, iid), owner, iid, aid)


async def decide(db: AsyncSession, owner: int, iid: int, aid: int, token: str, choice: str) -> None:
    try:
        signed = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid review") from exc
    async with metadata_write_scope(db):
        await db.execute(select(Issue.id).where(Issue.id == iid).with_for_update())
        view, cast = await _inspect(db, iid)
        review = _review(view, cast, owner, iid, aid)
        if signed != [owner, iid, aid, view.revision]:
            raise ValueError("Stale character review")
        profile = next((o.id for o in review.options if str(o.id) == choice), None)
        if (
            not profile
            and choice != "local"
            and not (choice == "undo" and review.member.state != "pending")
        ):
            raise ValueError("Invalid character choice")
        assignments = CharacterAssignments(
            revision=view.revision,
            profiles={review.member.name: "auto" if choice == "undo" else profile},
        )
        await save(db, iid, _validate(view, cast, tuple(cast.members), assignments))

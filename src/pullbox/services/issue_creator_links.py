"""Attach a navigation target to one saved credit, never to the shared Creator."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select

from pullbox.core.config_resolver import get_application_secret
from pullbox.models import Issue, IssueCreatorDecision
from pullbox.schemas.metadata_credits import canonical_role
from pullbox.services.creator_match_rules import initial_key
from pullbox.services.creator_registry import LEGACY_CV
from pullbox.services.creator_resolution import RELATED, cover_key
from pullbox.services.identity_names import close_spelling
from pullbox.services.metadata_writer_identity import metadata_write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.services.creator_match_rules import Group, Person
    from pullbox.services.relationship_projection import Claim


def fingerprint(value: object) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()


@dataclass(frozen=True)
class Candidate:
    person: Person
    group: Group
    roles: tuple[str, ...]
    evidence_key: str


@dataclass
class Review:
    creator_id: int
    credit: MetadataCredit
    credit_key: str
    record: IssueCreatorDecision | None
    options: tuple[Candidate, ...]

    @property
    def selected(self) -> Candidate | None:
        if self.record and self.record.decision == "confirmed":
            return next(
                (
                    o
                    for o in self.options
                    if o.person.id == self.record.profile_id
                    and o.evidence_key == self.record.evidence_key
                ),
                None,
            )
        return None

    @property
    def state(self) -> str:
        if (
            not self.record
            or self.record.decision == "undone"
            or self.record.credit_key != self.credit_key
        ):
            return "pending"
        if self.record.decision == "local":
            return "local"
        return "confirmed" if self.selected else "stale"

    def stamp(self) -> str:
        return fingerprint(
            (
                self.credit_key,
                self.options,
                self.state,
                self.record.revision if self.record else None,
            )
        )


def _similar(name: str, label: str) -> bool:
    # Suggestions only. Never use abbreviation or spelling distance for auto-linking.
    other = cover_key(label)
    if initial_key(name) == initial_key(other) or close_spelling(name, other):
        return True
    first, _, rest = name.partition(" ")
    given, _, last = other.partition(" ")
    return bool(
        rest
        and rest == last
        and min(len(first), len(given)) >= 4
        and (first.startswith(given) or given.startswith(first))
    )


def target(role: str, scope: str = "issue") -> str:
    return "cover" if scope == "cover" or role == "cover" or role.startswith("cover ") else "issue"


def editor_evidence(
    credit: MetadataCredit, namespace: str, external_id: str, claims: list[Claim]
) -> str | None:
    """A deliberate credited-as alias needs direct evidence for every selected target."""
    required = {target(r) for r in credit.role.split(", ")}
    evidence = sorted(
        {
            c
            for c in claims
            if c[4] != LEGACY_CV
            and c[3] in ("issue", "cover", "story", "production")
            and target(canonical_role(c[2]), c[3]) in required
        }
    )
    if {target(canonical_role(c[2]), c[3]) for c in evidence} != required:
        return None
    return fingerprint(("credited-as", namespace, external_id, evidence))


def candidates(
    credit: MetadataCredit,
    claims: list[Claim],
    groups: dict[int, Group],
    preferred: int | None,
    saved_evidence: str | None = None,
) -> tuple[Candidate, ...]:
    name = cover_key(credit.name)
    roles = set(credit.role.split(", "))
    cover_only = all(role.startswith("cover") for role in roles)
    compatible = roles | RELATED.get(credit.role, set())
    if "inker" in roles:
        compatible.add("artist")
    evidence: dict[int, set[Claim]] = defaultdict(set)
    people: dict[int, Person] = {}
    for claim in claims:
        pid, byline, raw, scope, source, _ = claim
        if (
            pid not in groups
            or source == LEGACY_CV
            or scope not in ("issue", "story", "production", "cover")
        ):
            continue
        role = canonical_role(raw)
        if scope == "cover" or role.startswith("cover"):
            if not cover_only:
                continue
        elif role in ("", "other") or role not in compatible:
            continue
        person = next(p for p in groups[pid] if p.id == pid)
        if any(_similar(name, n) for n in (byline, person.name, *person.aliases) if n):
            evidence[pid].add(claim)
            people[pid] = person
    # One choice per already linked group. Pin the particular attesting provider,
    # not its current group leader, which can change as more profiles arrive.
    choices: dict[int, Candidate] = {}
    # An explicitly chosen byline can be unrelated to the profile's spelling.
    # Only restore that exact decision, never offer this as an inferred match.
    if preferred in groups and saved_evidence:
        group = groups[preferred]
        person = next(p for p in group if p.id == preferred)
        direct = [c for c in claims if c[0] == preferred]
        if editor_evidence(credit, person.namespace, person.external_id, direct) == saved_evidence:
            labels = tuple(sorted({c[2] for c in direct}))
            choices[group[0].id] = Candidate(person, group, labels, saved_evidence)
    for pid in sorted(evidence, key=lambda k: (k != preferred, people[k].label)):
        person = people[pid]
        group = groups[pid]
        labels = tuple(
            sorted(
                {
                    ("cover " if sc == "cover" and not role.startswith("cover") else "") + role
                    for _, _, role, sc, _, _ in evidence[pid]
                }
            )
        )
        key = fingerprint((person.namespace, person.external_id, sorted(evidence[pid])))
        choices.setdefault(group[0].id, Candidate(person, group, labels, key))
    return tuple(choices.values())


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="issue-creator-choice-v1")


async def preview(
    db: AsyncSession,
    owner: int,
    issue_id: int,
    creator_id: int,
) -> tuple[Review, str]:
    from pullbox.services.relationship_projection import creator_memberships

    memberships, _ = await creator_memberships(db, [issue_id], review_id=creator_id)
    review = next(
        (r for r in memberships[issue_id].reviews.values() if r.creator_id == creator_id), None
    )
    if not review:
        raise ValueError("Credit no longer available")
    return review, _signer().dumps([owner, issue_id, creator_id, review.stamp()])


async def decide(
    db: AsyncSession,
    owner: int,
    issue_id: int,
    creator_id: int,
    token: str,
    choice: str,
) -> None:
    try:
        signed = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid review") from exc
    async with metadata_write_scope(db):
        await db.execute(select(Issue.id).where(Issue.id == issue_id).with_for_update())
        review, _ = await preview(db, owner, issue_id, creator_id)
        if signed != [owner, issue_id, creator_id, review.stamp()]:
            raise ValueError("Stale review")
        option = next((o for o in review.options if str(o.person.id) == choice), None)
        if (
            not option
            and choice != "local"
            and not (choice == "undo" and review.state != "pending")
        ):
            raise ValueError("Invalid choice")
        record = review.record
        if not record:
            record = IssueCreatorDecision(issue_id=issue_id, creator_id=creator_id, revision=0)
            db.add(record)
        record.credit_key = review.credit_key
        record.decision = "confirmed" if option else "undone" if choice == "undo" else "local"
        record.profile_id = option.person.id if option else None
        record.evidence_key = option.evidence_key if option else None
        record.revision += 1
        await db.flush()

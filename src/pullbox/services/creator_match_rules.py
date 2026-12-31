"""Compare verified billing for a single pair of providers at a time."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations, product
from typing import TYPE_CHECKING

from pullbox.schemas.metadata_credits import canonical_role
from pullbox.services.creator_registry import LEGACY_CV, exact_cover_code
from pullbox.services.identity_names import close_spelling, spelling_pairs
from pullbox.services.identity_names import normalized as normalized

if TYPE_CHECKING:
    from pullbox.models import CreatorMatch

MIN_SHARED_ISSUES = 2
LABELS = {"metron": "Metron", "locg": "LOCG", "gcd": "GCD", "comicvine": "Comic Vine"}
_ROLES = frozenset(
    (
        "writer",
        "script",
        "plotter",
        "artist",
        "penciller",
        "inker",
        "colorist",
        "letterer",
        "illustrator",
        "editor",
        "assistant editor",
        "associate editor",
        "designer",
        "translator",
        "cover",
        "cover artist",
        "cover penciller",
        "cover inker",
        "cover colorist",
    )
)

type Pair = tuple[int, int]
type Group = tuple[Person, ...]


def initial_key(label: str) -> str:
    """Index a normalized primary name for comparison, not as a new alias."""
    match = re.fullmatch(r"([^\W\d_]{2,}) [^\W\d_]\.? ([^\W\d_]{2,})", label)
    if match and match[2] not in {"jr", "sr", "ii", "iii", "iv"}:
        return f"{match[1]} {match[2]}"
    return label


def _abbreviated(name: str) -> str:
    parts = name.split()
    if len(parts) < 2:
        return ""
    return " ".join([*(p[0] for p in parts[:-1]), parts[-1]])


@dataclass(frozen=True)
class Person:
    id: int
    namespace: str
    external_id: str
    name: str
    aliases: tuple[str, ...]
    cv: str | None
    gcd: str | None

    @property
    def label(self) -> str:
        return f"{LABELS[self.namespace]} #{self.external_id}"

    def claim(self, namespace: str) -> str | None:
        return self.cv if namespace == "comicvine" else self.gcd if namespace == "gcd" else None


@dataclass(frozen=True)
class IssueRef:
    id: int
    series_id: int
    title: str
    number: str


@dataclass(frozen=True, order=True)
class Evidence:
    role: str
    scope: str
    source: str
    upc: str
    credited_as: str
    identity: int
    parent: int
    identity_revision: int
    parent_revision: int
    content_id: str = ""

    @property
    def signal(self) -> tuple[str, str] | None:
        role = canonical_role(self.role)
        if self.source == LEGACY_CV or role not in _ROLES:
            return None
        if self.scope == "cover":
            code = exact_cover_code(self.upc)
            return (role.removeprefix("cover "), code) if code else None
        if self.scope not in ("issue", "story") or role.startswith("cover"):
            return None
        return (role, "main")

    @property
    def label(self) -> str:
        role = self.role.title() or "Unspecified"
        return (
            f"Cover: {role}"
            if self.scope == "cover" and not self.role.startswith("cover")
            else role
        )


def _identity_signals(credits: set[Evidence]) -> set[tuple[str, str]]:
    """Compare one profile on one issue without changing its credited roles."""
    signals: set[tuple[str, str]] = set()
    story_art: dict[tuple[str, int, str], str] = {}
    for credit in credits:
        signal = credit.signal
        if signal is None:
            continue
        signals.add(signal)
        role, scope = signal
        if (
            scope == "main"
            and credit.scope == "story"
            and credit.content_id
            and role in {"penciller", "inker"}
        ):
            # Never combine separate stories or stitch GCD Local and API together.
            story = (credit.source, credit.identity, credit.content_id)
            if story_art.setdefault(story, role) != role:
                signals.add(("artist", "main"))
    return signals


def key(left: Group, right: Group) -> str:
    identities = [[(p.id, p.namespace, p.external_id) for p in group] for group in (left, right)]
    return hashlib.sha256(json.dumps(identities).encode()).hexdigest()


@dataclass
class Roster:
    groups: dict[int, Group]
    disputed: set[int]
    saved: dict[Pair, CreatorMatch]
    issues: dict[int, IssueRef] = field(default_factory=dict)
    credits: dict[int, dict[int, set[Evidence]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(set))
    )
    names: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    owners: dict[tuple[str, str], set[int]] = field(default_factory=lambda: defaultdict(set))
    initial_forms: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def register(self, p: Person, value: str) -> None:
        label = normalized(value)
        if label:
            self.names[p.id].add(label)
            self.owners[p.namespace, label].add(p.id)
            base = initial_key(label)
            if base != label:
                self.initial_forms[base].add(label)

    def billing(self, group: Group) -> dict[int, set[Evidence]]:
        result: dict[int, set[Evidence]] = defaultdict(set)
        for p in group:
            for iid, credits in self.credits[p.id].items():
                result[iid].update(credits)
        return result

    def pairs(self) -> set[Pair]:
        # Candidate generation is issue-local. A surname or alias by itself is not a link.
        index: dict[tuple[int, str], set[int]] = defaultdict(set)
        initials: dict[tuple[int, str], set[int]] = defaultdict(set)
        short: set[int] = set()
        primary: dict[int, set[tuple[int, str]]] = defaultdict(set)
        for anchor, people in self.groups.items():
            for p in people:
                label = normalized(p.name)
                base = initial_key(label)
                abbreviation = _abbreviated(label)
                if abbreviation and any(len(t.rstrip(".")) == 1 for t in label.split()[:-1]):
                    short.add(anchor)
                for iid in self.credits[p.id]:
                    primary[iid].add((anchor, label))
                    index[iid, base].add(anchor)
                    for name in self.names[p.id]:
                        index[iid, name].add(anchor)
                    if abbreviation:
                        initials[iid, abbreviation].add(anchor)
        pairs = {pair for ids in index.values() for pair in combinations(sorted(ids), 2)}
        for names in primary.values():
            pairs.update(spelling_pairs(names))
        pairs.update(
            (a, b)
            for ids in initials.values()
            for a, b in combinations(sorted(ids), 2)
            if a in short or b in short
        )
        return {
            pair
            for pair in pairs
            if self.groups[pair[0]][0].namespace != self.groups[pair[1]][0].namespace
        }

    def blocker(self, left: Group, right: Group) -> str:
        people = left + right
        if len({p.namespace for p in people}) != len(people):
            return "These profiles already have different IDs from the same provider."
        if any(p.id in self.disputed for p in people):
            return "More than one Metron profile claims the same provider ID."
        for p in people:
            for other in people:
                claim = p.claim(other.namespace)
                if claim and claim != other.external_id:
                    return "Metron identifies a different creator. Check the linked provider IDs."
        return ""

    def _name_reason(self, a: Person, b: Person) -> str:
        name, other = normalized(a.name), normalized(b.name)
        base = initial_key(name)
        if name != other and base != initial_key(other):
            if close_spelling(name, other):
                return "Similar spelling. Verify these are the same person before linking."
            return "Primary names differ. Check aliases, initials and credited names."
        words = re.findall(r"[^\W\d_]+", name)
        if (
            len([w for w in words if len(w) > 1 and w not in ("jr", "sr", "ii", "iii", "iv")]) < 2
            or len(words[0]) < 2
        ):
            return "An abbreviated or single name needs confirmation."
        forms = {name}
        if name != other:
            initials = self.initial_forms[base]
            if len({form.split()[1].rstrip(".") for form in initials}) > 1:
                return "Conflicting middle initials. Verify these profiles before linking."
            forms = {base, *initials}
        if any(
            len({pid for form in forms for pid in self.owners.get((ns, form), ())}) > 1
            for ns in LABELS
        ):
            return "Another profile from the same provider uses this name or alias."
        return ""

    def reason(self, left: Group, right: Group) -> str:
        # Explicit IDs can join spelling variants. Require both the name and
        # the two qualifying credits on one pair, not on every linked profile.
        name_reason = ""
        shared: set[int] = set()
        cover = False
        for a, b in product(left, right):
            if reason := self._name_reason(a, b):
                name_reason = name_reason or reason
                continue
            support: dict[str, set[tuple[int, str]]] = defaultdict(set)
            for iid in self.credits[a.id].keys() & self.credits[b.id].keys():
                shared.add(iid)
                one, two = self.credits[a.id][iid], self.credits[b.id][iid]
                cover |= any(c.scope == "cover" for c in one | two)
                common = _identity_signals(one) & _identity_signals(two)
                issue = self.issues[iid]
                for role, kind in common:
                    bucket = "cover" if kind != "main" else "main"
                    votes = support[f"{bucket}:{role}"]
                    votes.add((issue.series_id, issue.number))
                    if len(votes) >= MIN_SHARED_ISSUES:
                        return ""
        if not shared and name_reason:
            return name_reason
        if len(shared) < MIN_SHARED_ISSUES:
            return "Fewer than two shared issues."
        if cover:
            return "Cover credits need the same role and exact edition on two issues."
        return "No single provider pair verifies compatible roles on two issues."

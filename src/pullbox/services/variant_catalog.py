"""Per-issue variant views. Original observations and owned editions stay independent."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueCoverListing
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.locg_editions import Edition

_NAMESPACES = {"gcd_local": "gcd", "gcd_api_v2": "gcd", "metron_api": "metron", "locg": "locg"}
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth")
_PRINT = re.compile(
    r"\b(\d{1,3}(?:st|nd|rd|th|(?=\s+printing\b))|" + "|".join(_ORDINALS) + r")\s+print(?:ing)?\b"
)
_LETTER = re.compile(r"\bcover\s+([a-z]{1,2})\b")
_RATIO = re.compile(r"\b1:\d{1,5}\b")
_GENERIC = {"cover", "variant", "cardstock", "incentive", "exclusive", "art"}
_SPECIAL = {
    "virgin",
    "foil",
    "sketch",
    "facsimile",
    "blank",
    "metal",
    "lenticular",
    "frame",
    "wraparound",
    "connecting",
    "signed",
    "trade",
    "ratio",
}


@dataclass(frozen=True)
class Listing:
    id: int
    source: str
    external_id: str | None
    series: str
    base: str
    identity: int
    revision: int
    name: str
    image_url: str | None = None
    barcode: str | None = None
    sku: str | None = None
    ratio: str | None = None
    designation: str | None = None
    printing: str | None = None
    parent_identity: int = 0
    parent_revision: int = 0
    category: str = "other"

    @property
    def provider(self) -> str:
        return _NAMESPACES[self.source]

    @property
    def key(self) -> str:
        # Metron may supply no cover ID. Never put a remote URL in a filename or public route.
        native = self.external_id or (self.sku, self.image_url, self.name)
        identity = (self.provider, self.series, self.base, native)
        return hashlib.sha256(repr(identity).encode()).hexdigest()


@dataclass(frozen=True)
class Group:
    rows: tuple[Listing, ...]

    @property
    def anchor(self) -> Listing:
        return self.rows[0]


@dataclass(frozen=True)
class _Evidence:
    upc: str | None
    caption: str | None
    keywords: frozenset[str]
    printing: str | None
    ratio: str | None
    sku: str | None
    letter: str | None
    special: frozenset[str]
    plain_print: bool
    blank: bool

    @property
    def blank_letter(self) -> str | None:
        return self.letter if self.blank and "sketch" not in self.special else None

    @property
    def marketed_caption(self) -> str | None:
        """Candidate key only. This weaker wording requires separate corroboration."""
        if not self.caption:
            return None
        tokens = [w for w in self.caption.split() if w not in {"unlimited", "virgin"}]
        if len([w for w in tokens if w not in self.special and len(w) > 1]) < 2:
            return None
        return " ".join(tokens)


def _caption(source: str, caption: str) -> str:
    name = unicodedata.normalize("NFKC", caption).casefold()
    if source == "locg":
        name = re.sub(r"^.*#\S+\s+", "", name)
    return name


def _designation(name: str) -> re.Match[str] | None:
    match = _LETTER.search(name)
    if not match or match[1] in {"by", "of", "in", "on", "to"} or _LETTER.search(name, match.end()):
        return None
    if match.start() and (
        len(match[1]) != 1 or not re.match(r"\s*(?:$|[-:\u2013\u2014])", name[match.end() :])
    ):
        return None
    return match


def needs_label_check(source: str, caption: str) -> bool:
    """Limit upgrade and late credit checks to labels affected by these rules."""
    name = _caption(source, caption)
    marker = _designation(name)
    printing = _PRINT.search(name)
    return bool(
        (marker and marker.start())
        or (printing and printing[0].endswith("print"))
        or (not marker and _LETTER.match(name))
    )


def _evidence(row: Listing) -> _Evidence:
    name = _caption(row.source, row.name)
    marker = _designation(name)
    letter = (row.designation or (marker[1] if marker else "")).upper() or None
    # Keep non-prefix letters in the strict caption. Removing them here would
    # silently admit a weaker name-only match before checking the artist.
    if marker and not marker.start():
        name = name[marker.end() :].strip()
    ratio = _RATIO.search(name)
    if ratio:
        name = name.replace(ratio[0], "")
    printing = None
    if m := _PRINT.search((row.printing or name).casefold()):
        printing = str(_ORDINALS.index(m[1]) + 1) if m[1] in _ORDINALS else m[1].rstrip("stndrh")
    words = [w for w in re.findall(r"[^\W_]+", _PRINT.sub("", name)) if w not in _GENERIC]
    special = frozenset(w for w in words if w in _SPECIAL)
    tokens = [w for w in words if w not in special]
    # Two initials and a surname (A. L. Kaplan) are not a bare surname.
    initials = (
        len(tokens) == 3
        and all(len(w) == 1 and w.isalpha() for w in tokens[:2])
        and len(tokens[2]) > 1
    )
    caption = " ".join(words) if initials or sum(len(w) > 1 for w in tokens) >= 2 else None
    keywords = frozenset(
        "".join(c for c in unicodedata.normalize("NFD", word) if not unicodedata.combining(c))
        for word in tokens
        if len(word) > 1 and word not in {"unlimited", "black", "white", "and", "blind", "bag"}
    )
    return _Evidence(
        exact_cover_code(row.barcode),
        caption,
        keywords,
        printing,
        row.ratio or (ratio[0] if ratio else None),
        row.sku,
        letter,
        special,
        bool(printing and not words),
        words in (["blank"], ["blank", "sketch"]),
    )


def _supports_code(facts: list[_Evidence]) -> bool:
    """Even a complete barcode can be reused or transposed between covers."""
    named = [f.keywords for f in facts if f.keywords]
    if named and not frozenset.intersection(*named):
        return False
    return (
        len(named) == len(facts)
        or all("blank" in f.special for f in facts)
        or all(f.letter for f in facts)
        or all(f.ratio for f in facts)
    )


def _omitted_treatment(rows: list[Listing], facts: list[_Evidence]) -> bool:
    """A matching UPC alone cannot resolve two independently described covers."""
    # Local and API observations of a single GCD record are one witness.
    paired = list(zip(rows, facts, strict=True))
    coded = {r.provider for r, f in paired if f.upc}
    if len(coded) < 2:
        return False
    styles = {f.special for f in facts}
    if len(styles) != 2:
        return False
    plain, detailed = sorted(styles, key=len)
    extra = detailed - plain
    detailed_sources = {r.provider for r, f in paired if f.special == detailed}
    plain_sources = {r.provider for r, f in paired if f.special == plain}
    if detailed_sources & plain_sources:
        return False
    if plain == {"blank"} and detailed == {"blank", "sketch"}:
        return all(f.blank and f.letter for f in facts)
    if (
        not plain < detailed
        or len(extra) != 1
        or not extra <= {"virgin", "foil", "wraparound"}
        or any(not f.caption for f in facts)
    ):
        return False
    captions = {
        tuple(word for word in f.caption.split() if word not in extra) for f in facts if f.caption
    }
    if len(captions) != 1:
        return False
    letters = {r.provider for r, f in paired if f.letter}
    ratios = {r.provider for r, f in paired if f.ratio}
    return len(letters) >= 2 or len(ratios) >= 2 or len(detailed_sources) >= 2


def _marketing_omission(rows: list[Listing], facts: list[_Evidence]) -> bool:
    # Never treat Unlimited and Unlockable as synonyms. Only the former can be
    # omitted, with two matching full codes and a third witness to the treatment.
    paired = list(zip(rows, facts, strict=True))
    if not all(f.marketed_caption for f in facts):
        return False
    if not any(f.caption and "unlimited" in f.caption.split() for f in facts):
        return False
    coded = {r.provider for r, f in paired if f.upc}
    detailed = {r.provider for r, f in paired if "virgin" in f.special and f.letter}
    plain = {r.provider for r, f in paired if "virgin" not in f.special}
    return (
        len(coded) >= 2
        and len(detailed) >= 2
        and bool(plain & coded)
        and not plain & detailed
        and len({f.special - {"virgin"} for f in facts}) == 1
    )


def _credited_caption(row: Listing, letter: str, artist: str) -> str | None:
    name = _caption(row.source, row.name)
    marker = _designation(name)
    if not marker or marker[1].upper() != letter:
        return None
    name = name[: marker.start()] + " " + name[marker.end() :]
    name = _RATIO.sub(" ", _PRINT.sub(" ", name))
    words = " ".join(re.findall(r"[^\W_]+", name)).removesuffix(" variant")
    # Move only the complete credited byline, not arbitrary title words.
    padded = f" {words} "
    if padded.count(f" {artist} ") != 1:
        return None
    return padded.replace(f" {artist} ", " ").strip()


def _credited_letter(rows: list[Listing], letter: str, artists: dict[int, set[str]]) -> bool:
    if not any(r.source == "locg" for r in rows):
        return False
    for row in rows:
        if row.source != "gcd_local":
            continue
        marker = _designation(_caption(row.source, row.name))
        if not marker or not marker.start():
            continue
        for byline in artists.get(row.id, ()):
            words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", byline).casefold())
            if len(words) < 2:
                continue
            captions = {_credited_caption(r, letter, " ".join(words)) for r in rows}
            if len(captions) == 1 and None not in captions:
                return True
    return False


def consolidate(
    rows: Iterable[Listing], *, artists: dict[int, set[str]] | None = None
) -> list[Group]:
    """Combine native IDs first, then unique proofs. A tie is not a match."""
    native: dict[str, list[Listing]] = defaultdict(list)
    for row in rows:
        native[row.key].append(row)
    evidence = {row.id: _evidence(row) for items in native.values() for row in items}
    # A reprint often repeats the original caption. Test uniqueness only
    # within one printing, without ever splitting a provider's native ID.
    editions: dict[str | None, list[list[Listing]]] = defaultdict(list)
    result: list[Group] = []
    for items in native.values():
        items.sort(key=lambda x: x.id)
        printings = {
            evidence[r.id].printing or ("reprint" if r.category == "reprint" else None)
            for r in items
        }
        if len(printings) == 1:
            editions[printings.pop()].append(items)
        else:
            result.append(Group(tuple(items)))
    for groups in editions.values():
        result.extend(_consolidate_printing(groups, evidence, artists))
    return sorted(result, key=lambda g: g.anchor.id)


def _consolidate_printing(
    groups: list[list[Listing]], evidence: dict[int, _Evidence], artists: dict[int, set[str]] | None
) -> list[Group]:
    code_keys: dict[str, set[str]] = defaultdict(set)
    sku_keys: dict[str, set[str]] = defaultdict(set)
    for items in groups:
        for row in items:
            if upc := evidence[row.id].upc:
                code_keys[upc].add(row.key)
            if sku := evidence[row.id].sku:
                sku_keys[sku].add(row.key)
    # Revisit full codes only after strict captions have attached corroborating
    # listings. This also keeps a conflict in an attached listing disqualifying.
    for field in (
        "upc",
        "sku",
        "caption",
        "printing",
        "blank_letter",
        "corroborated_upc",
        "marketed_caption",
        "letter",
    ):
        if field == "letter" and not artists:
            continue
        key = "upc" if field == "corroborated_upc" else field
        by_value: dict[str, list[int]] = defaultdict(list)
        for i, items in enumerate(groups):
            values = {getattr(evidence[r.id], key) for r in items} - {None}
            # Conflicting captions within an already corroborated group cannot
            # decide which of two different covers from a third source belongs.
            if len(values) == 1:
                by_value[values.pop()].append(i)
        for value, indices in by_value.items():
            if len(indices) < 2:
                continue
            joined = [r for i in indices for r in groups[i]]
            if len({r.provider for r in joined}) != len({r.key for r in joined}):
                continue
            facts = [evidence[r.id] for r in joined]
            if any(
                len({getattr(f, k) for f in facts if getattr(f, k)}) > 1
                for k in ("upc", "sku", "printing", "ratio", "letter")
            ):
                continue
            if field in {"upc", "sku"} and not _supports_code(facts):
                continue
            if field == "corroborated_upc":
                if not _omitted_treatment(joined, facts):
                    continue
            elif field == "marketed_caption":
                if not _marketing_omission(joined, facts):
                    continue
            elif len({f.special for f in facts}) > 1:
                continue
            if field == "letter":
                if not artists or not _credited_letter(joined, value, artists):
                    continue
                if any(f.sku and not sku_keys[f.sku] <= {r.key for r in joined} for f in facts):
                    continue
            if field in {"marketed_caption", "letter", "printing"}:
                # A caption must not hide a competing listing for the same code.
                joined_keys = {r.key for r in joined}
                if any(f.upc and not code_keys[f.upc] <= joined_keys for f in facts):
                    continue
            if field == "blank_letter" and (
                not all(f.blank_letter for f in facts) or not any(f.upc for f in facts)
            ):
                continue
            if field == "printing":
                # A bare ordinal is useful only with a unique edition-specific UPC,
                # not to combine two different named covers of one printing.
                named = {r.key for r in joined if not evidence[r.id].plain_print}
                if (
                    len(named) != 1
                    or not any(f.plain_print for f in facts)
                    or not any(f.upc and f.upc.endswith(value) and len(value) == 1 for f in facts)
                ):
                    continue
            groups[indices[0]] = sorted(joined, key=lambda r: r.id)
            for i in indices[1:]:
                groups[i] = []
        groups = [items for items in groups if items]
    return [Group(tuple(items)) for items in groups]


async def catalog(
    db: AsyncSession,
    sid: int | None,
    *,
    iid: int | None = None,
    issue_ids: Sequence[int] | None = None,
) -> dict[int, list[Group]]:
    if sid is None and issue_ids is None:
        raise ValueError("Catalog requires a series or issue scope")
    issue = IssueExternalIdentity
    parent = SeriesExternalIdentity
    cover = IssueCoverListing
    stmt = (
        select(Issue.id, Issue.series_id, issue, parent, cover)
        .select_from(Issue)
        .join(issue, issue.issue_id == Issue.id)
        .outerjoin(
            parent,
            (parent.series_id == Issue.series_id)
            & (parent.identity_namespace == issue.identity_namespace),
        )
        .join(cover, cover.identity_id == issue.id)
        .where(
            (parent.verification_state == IdentityVerificationState.VERIFIED)
            | (parent.id.is_(None) & (cover.source == "locg")),
            issue.verification_state == IdentityVerificationState.VERIFIED,
            cover.source.in_(_NAMESPACES.keys()),
        )
    )
    if sid is not None:
        stmt = stmt.where(Issue.series_id == sid)
    if issue_ids is not None:
        stmt = stmt.where(Issue.id.in_(issue_ids))
    if iid is not None:
        stmt = stmt.where(Issue.id == iid)
    members: dict[int, list[Listing]] = defaultdict(list)
    editions: dict[int, Edition | None] = {}
    for key, owner, link, series, row in await db.execute(
        stmt.execution_options(populate_existing=True)
    ):
        if _NAMESPACES[row.source] != link.identity_namespace:
            continue
        if row.source != "metron_api" and (
            not row.external_id
            or not re.fullmatch(r"[1-9][0-9]{0,18}", row.external_id)
            or row.external_id == link.external_id
        ):
            continue
        if series is None:
            # A confirmed standalone publication owns no LOCG series link.
            # Require its current confirmation, not merely a missing parent.
            from pullbox.services.locg_editions import linked_edition

            if owner not in editions:
                editions[owner] = await linked_edition(db, owner)
            edition = editions[owner]
            if not edition or edition.identity_id != link.id or edition.issue_id != key:
                continue
            external, parent_id, revision = edition.parent_id, 0, edition.event_id
        else:
            external, parent_id, revision = series.external_id, series.id, series.revision
        members[key].append(
            Listing(
                row.id,
                row.source,
                row.external_id,
                external,
                link.external_id,
                link.id,
                link.revision,
                row.name,
                row.image_url,
                row.barcode,
                row.sku,
                row.ratio,
                row.designation,
                row.printing,
                parent_id,
                revision,
                row.category,
            )
        )
    artists = await _cover_artists(db, members)
    return {key: consolidate(rows, artists=artists) for key, rows in members.items()}


async def _cover_artists(
    db: AsyncSession, members: dict[int, list[Listing]]
) -> dict[int, set[str]]:
    from pullbox.models import IssueVariantCredit as Credit
    from pullbox.services.creator_profiles import verified_variant_credits

    candidates = (
        row.id
        for rows in members.values()
        if any(r.source == "locg" for r in rows)
        for row in rows
        if row.source == "gcd_local"
        and (marker := _designation(_caption(row.source, row.name)))
        and marker.start()
    )
    artists: dict[int, set[str]] = defaultdict(set)
    for batch in batched(candidates, 400):
        query = (
            verified_variant_credits()
            .where(
                IssueCoverListing.id.in_(batch),
                Credit.role.in_(
                    (
                        "penciller",
                        "cover penciller",
                        "artist",
                        "cover artist",
                        "painter",
                        "painting",
                    )
                ),
            )
            .with_only_columns(IssueCoverListing.id, Credit.credited_as)
        )
        for lid, name in await db.execute(query):
            artists[lid].add(name)
    return artists

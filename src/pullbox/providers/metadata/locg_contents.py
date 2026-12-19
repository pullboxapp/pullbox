"""Read only the index and cover groups on an already verified LOCG issue."""

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from typing import Any, Literal

from pullbox.core.archive_metadata_fields import xml_credit_role
from pullbox.schemas.creator import CreatorEvidence, billing
from pullbox.schemas.metadata_catalog import CatalogCover, LocgContent
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredits, parse_credits
from pullbox.schemas.metadata_issue_universes import IssueUniverseList, universe_choices
from pullbox.schemas.metadata_labels import MAX_ISSUE_CHARACTERS, selectable_labels
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    MAX_INDEXED_CONTENTS,
    ContentAttribution,
    IndexedAppearance,
)

MAX_CREATOR_EVIDENCE = 4096
MAX_ALTERNATE_COVERS = 1000
MAX_DESCRIPTION = 16000
type LimitCheck = Callable[[str, int, int], bool]


def _cached_limit(field: str, observed: int, limit: int) -> bool:
    """Cache restoration must apply the same limits without repeating live diagnostics."""
    return observed > limit


_ORIGIN = "https://leagueofcomicgeeks.com"
_HOST = r"(?:https://(?:www\.)?leagueofcomicgeeks\.com)?"
_MEDIA = "https://s3.amazonaws.com/comicgeeks/"
_REMASTER = "story (recolor / remaster)"
_STORY = {
    _REMASTER,
    "story",
    "comic story",
    "backup",
    "backup story",
    "back-up story",
    "short story",
    "prose",
    "prose story",
    "text story",
    "story reprint",
    "reprint",
    "reprinted story",
    "feature story",
    "main story",
    "anthology story",
}


def _text(node: Any) -> str:
    return " ".join(node.text().split()) if node else ""


def _link(node: Any, kind: str) -> tuple[str, str] | None:
    url = node.attributes.get("href") if node else None
    match = re.fullmatch(_HOST + rf"(/{kind}/([1-9][0-9]{{0,18}})/[\w-]{{1,200}}/?)", url or "")
    return (match[2], _ORIGIN + match[1]) if match else None


def _image(img: Any, path: str, key: str) -> str | None:
    if img:
        for attr in ("data-src", "src"):
            url = (img.attributes.get(attr) or "").split("?")[0]
            if url == f"{_MEDIA}{path}/medium-{key}.jpg":
                return url
    return None


def alternate_covers(
    tree: Any, issue_id: int, slug: str | None, exceeded: LimitCheck
) -> tuple[CatalogCover, ...]:
    found: dict[str, CatalogCover] = {}
    ambiguous = set()
    for group in tree.css(".variant-cover-list details"):
        label = _text(group.css_first("summary"))
        if not label or len(label) > 255:
            continue
        category = {
            "open order covers": "open_order",
            "reprints": "reprint",
            "incentive covers": "incentive",
            "retailer exclusives": "retailer_exclusive",
        }.get(label.casefold(), "other")
        for a in group.css("a[href]"):
            match = re.fullmatch(
                _HOST + rf"(/comic/{issue_id}/([\w-]{{1,200}})/?\?variant=([1-9][0-9]{{0,18}}))",
                a.attributes.get("href") or "",
            )
            if not match or (slug and slug != match[2]) or match[3] == str(issue_id):
                continue
            key = match[3]
            img = a.css_first("img")
            name = " ".join(
                (
                    (img.attributes.get("alt") if img else None)
                    or a.attributes.get("data-original-title")
                    or a.attributes.get("title")
                    or ""
                ).split()
            )
            if not 0 < len(name) <= 1024:
                continue
            letter = re.search(r"\bCover ([A-Z]{1,2})\b", name)
            ratio = re.search(r"\b(1:[1-9][0-9]{0,5})\b", name) if category == "incentive" else None
            printing = re.search(r"\b([1-9][0-9]{0,2}(?:st|nd|rd|th) Printing)\b", name, re.I)
            item = CatalogCover.model_validate(
                dict(
                    external_id=key,
                    name=name,
                    original_group=label,
                    category=category,
                    resource_url=_ORIGIN + match[1],
                    image_url=_image(img, "comics/covers", key),
                    designation=letter[1] if letter else None,
                    ratio=ratio[1] if ratio else None,
                    printing=printing[1] if printing else None,
                )
            )
            if found.setdefault(key, item) != item:
                ambiguous.add(key)
            if exceeded("alternate_covers", len(found), MAX_ALTERNATE_COVERS):
                return ()
    return tuple(item for key, item in found.items() if key not in ambiguous)


def _cast(panel: Any, exceeded: LimitCheck) -> tuple[IndexedAppearance, ...]:
    worlds: dict[str, IndexedAppearance] = {}
    people: dict[str, IndexedAppearance] = {}
    for section in panel.css('section[id^="characters-"]'):
        universe_id = None
        for node in section.css(".section-header, .col-auto:not(.avatar)"):
            if "section-header" in node.attributes.get("class", "").split():
                links = node.css('a[href*="/universe/"]')
                universe_id = None
                if len(links) == 1 and (world := _link(links[0], "universe")):
                    universe_id, url = world
                    worlds[universe_id] = IndexedAppearance(
                        kind="universes",
                        name=_text(links[0]),
                        resource_url=url,
                        external_id=universe_id,
                        resource_external_id=universe_id,
                    )
                continue
            if not node.css_first(".name, .avatar, .character-type"):
                continue
            names = node.css(".name a")
            if len(names) != 1 or not (person := _link(names[0], "character")):
                raise ValueError("Ambiguous character card")
            key, url = person
            item = IndexedAppearance(
                kind="characters",
                external_id=key,
                resource_external_id=key,
                name=_text(names[0]),
                resource_url=url,
                universe_external_id=universe_id,
                role=_text(node.css_first(".character-type")) or None,
                alternate_name=_text(node.css_first(".real-name")) or None,
                image_url=_image(node.css_first(".avatar img"), "characters/avatars", key),
            )
            if people.setdefault(key, item) != item:
                raise ValueError("Conflicting character cards")
    if exceeded("story_characters", len(people), MAX_CONTENT_VALUES) or exceeded(
        "story_universes", len(worlds), MAX_CONTENT_VALUES
    ):
        raise ValueError("Oversized story roster")
    return (*worlds.values(), *people.values())


def _credits(
    panel: Any, scope: Literal["story", "cover", "production"]
) -> tuple[ContentAttribution, ...]:
    selector = {
        "story": 'section[id^="creators-"]',
        "cover": "#cover-artists",
        "production": "#credits-production",
    }[scope]
    # Portraits can be siblings of the billing cards. Never pair them by position.
    portraits = {
        value.partition("?")[0]
        for img in panel.css(f"{selector} .avatar img")
        for attr in ("src", "data-src")
        if (value := img.attributes.get(attr))
    }
    entries = []
    for card in panel.css(f"{selector} .col-auto:not(.avatar)"):
        names, roles = card.css(".name a"), card.css(".role")
        if len(names) != 1 or len(roles) != 1 or not (person := _link(names[0], "people")):
            raise ValueError("Ambiguous billing")
        image = f"{_MEDIA}people/avatars/medium-{person[0]}.jpg"
        entries.append(
            ContentAttribution(
                role=_text(roles[0]),
                linked_person_id=person[0],
                person_url=person[1],
                portrait_url=image if image in portraits else None,
                literal_text=_text(names[0]),
                credit_scope=scope,
            )
        )
    return tuple(entries)


def contents(tree: Any, exceeded: LimitCheck) -> tuple[LocgContent, ...] | None:
    """Only None means a legacy page where overview fallback is safe."""
    panels = tree.css("#stories details.story-item:not(.story-item-overview)")
    if exceeded("contents", len(panels), MAX_INDEXED_CONTENTS):
        return ()
    if not any(panel.css_first("summary") for panel in panels):
        return None
    seen: Counter[str] = Counter()
    entries = []
    for sequence, panel in enumerate(panels, 1):
        summary = panel.css_first("summary")
        if not summary:
            return ()
        title = _text(summary.css_first(".story-title"))
        parts = [
            p.strip()
            for p in _text(summary.css_first(".copy-really-small")).split("\N{MIDDLE DOT}")
            if p.strip()
        ]
        pages = (
            re.fullmatch(r"(\d{1,6})(?:\.(\d{1,3}))? pages?", parts[-1], re.I) if parts else None
        )
        if pages:
            parts.pop()
        label = (parts[-1] if parts else "Unknown")[:255]
        kind: Literal["story", "preview", "supplement"] = "supplement"
        if label.casefold() in _STORY:
            kind = "story"
        elif re.search(r"\b(excerpt|preview|sampler)\b", label, re.I):
            kind = "preview"
        origin = _link(summary.css_first('a[href*="/comic/"]'), "comic")
        ids = {
            m[1]
            for n in panel.css("section[id]")
            if (
                m := re.fullmatch(r"(?:creators|characters)-([1-9][0-9]{0,18})", n.attributes["id"])
            )
        }
        key = next(iter(ids)) if len(ids) == 1 else ""
        if not key or seen[key]:
            digest = hashlib.sha256(f"{key}\n{label}\n{title}\n{origin}".encode()).hexdigest()[:32]
            seen[digest] += 1
            key = f"local:{digest}:{seen[digest]}"
        seen[key] += 1
        cast_incomplete = credits_incomplete = False
        try:
            cast = _cast(panel, exceeded)
        except ValueError:
            cast = ()
            cast_incomplete = True
        try:
            credits = _credits(panel, "story")
            if exceeded("story_credits", len(credits), MAX_CONTENT_VALUES):
                credits = ()
                credits_incomplete = True
        except ValueError:
            credits = ()
            credits_incomplete = True
        entries.append(
            LocgContent(
                external_id=key,
                sequence_number=sequence,
                title=title[:255] or None,
                title_inferred=title.startswith("[") and title.endswith("]"),
                content_type=label,
                content_kind=kind,
                related_issue_external_id=origin[0] if origin else None,
                page_count_thousandths=int(pages[1]) * 1000 + int((pages[2] or "").ljust(3, "0"))
                if pages
                else None,
                page_count_uncertain=False,
                appearances=cast,
                cast_incomplete=cast_incomplete,
                credits_incomplete=credits_incomplete,
                credits=credits,
            )
        )
    return tuple(entries)


def issue_titles(
    entries: tuple[LocgContent, ...], exceeded: LimitCheck = _cached_limit
) -> tuple[str, ...] | None:
    titles = {
        e.title.casefold(): e.title
        for e in entries
        if e.content_kind == "story" and e.title and not e.title_inferred and e.title.isprintable()
    }
    return (
        tuple(titles.values())
        if titles and not exceeded("story_titles", len(titles), 128)
        else None
    )


def restore_story_choices(value: object) -> object:
    """Repair old remaster classifications and missing casts without a provider read."""
    if not isinstance(value, dict) or not isinstance(raw := value.get("contents"), list):
        return value
    if not raw or len(raw) > MAX_INDEXED_CONTENTS:
        return value
    remaster = any(
        isinstance(row, dict)
        and row.get("content_kind") == "supplement"
        and isinstance(label := row.get("content_type"), str)
        and label.casefold() == _REMASTER
        for row in raw
    )
    recover_billing = not value.get("credits") and bool(value.get("creator_credits"))
    if not remaster and value.get("characters") is not None and not recover_billing:
        return value
    entries = tuple(
        e.model_copy(update={"content_kind": "story"})
        if e.content_kind == "supplement" and e.content_type.casefold() == _REMASTER
        else e
        for e in map(LocgContent.model_validate, raw)
    )
    stories = [e for e in entries if e.content_kind == "story"]
    # Old detail responses contain the full story index even when the flattened
    # issue exceeded the former limits. A story-only index lacks cover evidence.
    if recover_billing and stories and all(e.credits for e in stories):
        evidence = tuple(map(CreatorEvidence.model_validate, value["creator_credits"]))
        if all(c.scope in {"cover", "production"} for c in evidence) and (
            # This is the old cache writer's cutoff, not today's validation limit.
            sum(len(e.credits) for e in stories) + len(evidence) > 128
            or any(
                c.scope == "cover"
                and c.role
                in {"cover penciller", "cover inker", "cover penciler", "cover colourist"}
                for c in evidence
            )
        ):
            other = tuple(
                ContentAttribution(
                    literal_text=c.credited_as,
                    linked_person_id=c.person_id,
                    role=c.role,
                    credit_scope="cover" if c.scope == "cover" else "production",
                )
                for c in evidence
            )
            if credits := _display_credits(entries, other):
                value = {**value, "credits": credits}
    if not remaster and value.get("characters") is not None:
        return value
    large_cast = (
        len(
            {
                a.resource_external_id
                for e in stories
                for a in e.appearances
                if a.kind == "characters"
            }
        )
        > MAX_CONTENT_VALUES
    )
    characters, universes = (
        issue_cast(entries) if large_cast or all(e.appearances for e in stories) else (None, None)
    )
    if not remaster:
        names = {
            a.name.casefold() for e in stories for a in e.appearances if a.kind == "characters"
        }
        if not characters or (not large_cast and len(characters) == len(names)):
            return value
        return {
            **value,
            "universes": value.get("universes") or universes,
            "contents": entries,
            "characters": characters,
        }
    # A saved index has no cover/production roster. Never assemble partial credits from it.
    return {
        **value,
        "contents": entries,
        "characters": characters,
        "universes": universes,
        "story_titles": issue_titles(entries),
    }


def _character_labels(names: dict[str, str], alternates: dict[str, set[str]]) -> tuple[str, ...]:
    """Disambiguate the flat editor/XML labels, never the indexed character identities."""
    counts = Counter(name.casefold() for name in names.values())
    labels = names.copy()
    for key, name in names.items():
        if counts[name.casefold()] == 1:
            continue
        aliases = alternates.get(key)
        if aliases and len(aliases) == 1:
            labels[key] = f"{name} ({next(iter(aliases))})"

    # A qualified name might itself be another character's ordinary name.
    qualified = Counter(label.casefold() for label in labels.values())
    for key, label in labels.items():
        if counts[names[key].casefold()] > 1 and (
            label.casefold() in counts
            or qualified[label.casefold()] > 1
            or len(label) > 255
            or not label.isprintable()
        ):
            labels[key] = f"{names[key]} (LOCG #{key})"
    return tuple(labels.values())


def issue_cast(
    entries: tuple[LocgContent, ...],
    exceeded: LimitCheck = _cached_limit,
) -> tuple[tuple[str, ...] | None, IssueUniverseList | None]:
    names: dict[str, str] = {}
    alternates: dict[str, set[str]] = {}
    worlds: dict[str, str] = {}
    for entry in entries:
        if entry.content_kind != "story":
            continue
        if entry.cast_incomplete:
            return None, None
        for item in entry.appearances:
            if item.kind not in {"characters", "universes"}:
                continue
            group = names if item.kind == "characters" else worlds
            if group.setdefault(item.resource_external_id, item.name) != item.name:
                return None, None
            if item.kind == "characters" and item.alternate_name:
                alternates.setdefault(item.resource_external_id, set()).add(item.alternate_name)
    if not names:
        return None, None
    universes = universe_choices([{"name": n} for n in worlds.values()])
    if exceeded("characters", len(names), MAX_ISSUE_CHARACTERS):
        return None, universes
    labels = _character_labels(names, alternates)
    if not selectable_labels(labels, characters=True):
        return None, None
    return labels, universes


def issue_credits(
    entries: tuple[LocgContent, ...], tree: Any, exceeded: LimitCheck
) -> tuple[MetadataCredits | None, tuple[CreatorEvidence, ...]]:
    try:
        other = (*_credits(tree, "cover"), *_credits(tree, "production"))
    except ValueError:
        return None, ()
    evidence = tuple(
        credit
        for c in other
        for credit in billing(
            c.linked_person_id,
            c.literal_text,
            c.role,
            scope=c.credit_scope or "issue",
            url=c.person_url,
            image=c.portrait_url,
        )
    )
    if exceeded("creator_credits", len(evidence), MAX_CREATOR_EVIDENCE):
        evidence = ()
    return _display_credits(entries, other, exceeded), evidence


def _display_credits(
    entries: tuple[LocgContent, ...],
    other: tuple[ContentAttribution, ...],
    exceeded: LimitCheck = _cached_limit,
) -> MetadataCredits | None:
    if any(e.credits_incomplete for e in entries if e.content_kind == "story"):
        return None
    try:
        main = [c for entry in entries if entry.content_kind == "story" for c in entry.credits]
        if not main:
            return None
        people: dict[str, str] = {}
        names: dict[str, str] = {}
        roles: dict[str, set[str]] = {}
        for item in (*main, *other):
            name, key = item.literal_text, item.linked_person_id
            if (
                not name
                or not key
                or names.setdefault(name.casefold(), key) != key
                or people.setdefault(key, name) != name
            ):
                return None
            for role in item.role.lower().split(","):
                role = role.strip()
                if not role or (item.credit_scope == "cover" and xml_credit_role(role) != "cover"):
                    return None
                roles.setdefault(key, set()).add("cover" if role == "cover artist" else role)
        if exceeded("credits", len(roles), MAX_CREDITS):
            return None
        return parse_credits(
            [
                {"name": people[key], "role": ", ".join(sorted(items))}
                for key, items in roles.items()
            ]
        )
    except ValueError:
        return None

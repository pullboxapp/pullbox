"""Preserve schema-specific values while coordinating shared archive metadata."""

import csv
from collections import Counter, defaultdict, deque
from copy import deepcopy
from decimal import Decimal
from typing import Literal, cast
from xml.etree import ElementTree as ET

from pydantic import ValidationError

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.archive_metadata_fields import archive_language_code, normalize_comicinfo_aliases
from pullbox.core.comicinfo_text import descriptive_text
from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.core.genres import genre_name
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChoices,
    FileMetadataConflict,
    FileMetadataOption,
    SharedXmlChoices,
    SharedXmlField,
)
from pullbox.schemas.metadata_issue_arcs import ARC_LIST, IssueArcEntry
from pullbox.schemas.metadata_issue_prices import (
    PRICE_LIST,
    IssuePriceEntry,
    project_prices,
    xml_price_keys,
)
from pullbox.schemas.metadata_issue_universes import UNIVERSE_LIST, IssueUniverseEntry
from pullbox.schemas.metadata_labels import (
    LABEL_XML_PATHS,
    METRON_TITLE_LISTS,
    GenreProjection,
    selectable_labels,
)
from pullbox.schemas.metadata_snapshot import (
    ContentRating,
    MetadataSnapshot,
    MetadataValues,
    SharedAgeRating,
    paired_rating,
)

_SCHEMA_HINT = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
_CI_FIELDS = frozenset(
    [
        "Title",
        "Series",
        "Number",
        "Count",
        "Volume",
        "AlternateSeries",
        "AlternateNumber",
        "AlternateCount",
        "Summary",
        "Notes",
        "Year",
        "Month",
        "Day",
        "Writer",
        "Penciller",
        "Inker",
        "Colorist",
        "Letterer",
        "CoverArtist",
        "Editor",
        "Translator",
        "Publisher",
        "Imprint",
        "Genre",
        "Tags",
        "Web",
        "PageCount",
        "LanguageISO",
        "Format",
        "BlackAndWhite",
        "Manga",
        "Characters",
        "Teams",
        "Locations",
        "ScanInformation",
        "StoryArc",
        "StoryArcNumber",
        "SeriesGroup",
        "AgeRating",
        "CommunityRating",
        "MainCharacterOrTeam",
        "Review",
        "GTIN",
    ]
)
_PAGE_ATTRS = frozenset(
    ["Image", "Type", "DoublePage", "ImageSize", "Key", "Bookmark", "ImageWidth", "ImageHeight"]
)


class ArchiveMetadataRenderError(ValueError):
    """Fixed error code and field locator, not untrusted metadata content."""

    def __init__(self, code: str, field: str = "") -> None:
        self.code = code
        self.field = field
        super().__init__(code)


def preserved_roots(
    files: ArchiveMetadataFiles, *, allow_price_review: bool = False
) -> tuple[ET.Element, ET.Element]:
    roots = []
    for member, name in ((files.comicinfo, "ComicInfo"), (files.metroninfo, "MetronInfo")):
        if (
            member.entry_count > 1
            or member.diagnostics
            or (member.entry_count and member.payload is None)
        ):
            raise ArchiveMetadataRenderError("invalid_input", name)
        try:
            root = (
                parse_metadata_xml(member.payload, root_name=name, preserve_misc=True)
                if member.payload is not None
                else ET.Element(name)
            )
            if name == "ComicInfo":
                normalize_comicinfo_aliases(root)
                _validate_comicinfo(root)
            elif member.payload is not None:
                if root.get("version") not in {None, "1.0", "1.1"}:
                    raise ArchiveMetadataRenderError("unsupported_content", name)
                root.attrib.pop("version", None)
                root.attrib.pop(_SCHEMA_HINT, None)
                # Repair only the series attribute before full schema validation.
                # Alternate titles can be in different languages.
                series = root.find("Series")
                if series is not None and (code := archive_language_code(series.get("lang"))):
                    series.set("lang", code)
                for node in root.findall("IDS/ID"):
                    source = node.get("source", "").strip().casefold()
                    label = {
                        "comicvine": "Comic Vine",
                        "comic vine": "Comic Vine",
                        "metron": "Metron",
                        "gcd": "Grand Comics Database",
                        "grand comics database": "Grand Comics Database",
                        "locg": "League of Comic Geeks",
                        "league of comic geeks": "League of Comic Geeks",
                    }.get(source)
                    if label is not None:
                        node.set("source", label)
                for node in (*root.findall("GTIN/ISBN"), *root.findall("GTIN/UPC")):
                    if node.attrib or len(node):
                        raise ArchiveMetadataRenderError("unsupported_content", "GTIN")
                try:
                    validate_metroninfo_xml(ET.tostring(root, encoding="utf-8"))
                except MetadataXmlError as exc:
                    if exc.code != "invalid_schema" or not _only_price_values_invalid(root):
                        raise
                    if not allow_price_review:
                        raise ArchiveMetadataRenderError("invalid_price", "Prices") from exc
        except MetadataXmlError as exc:
            raise ArchiveMetadataRenderError("invalid_input", name) from exc
        roots.append(root)
    return roots[0], roots[1]


def _validate_comicinfo(root: ET.Element) -> None:
    if set(root.attrib) - {_SCHEMA_HINT} or (root.text or "").strip():
        raise ArchiveMetadataRenderError("unsupported_content", "ComicInfo")
    seen = set()
    for node in root:
        if not isinstance(node.tag, str):
            continue
        if node.tag in seen or (node.tail or "").strip():
            raise ArchiveMetadataRenderError("unsupported_content", "ComicInfo")
        seen.add(node.tag)
        if node.tag == "Pages":
            if node.attrib or (node.text or "").strip():
                raise ArchiveMetadataRenderError("unsupported_content", "Pages")
            for page in node:
                if not isinstance(page.tag, str):
                    continue
                if (
                    page.tag != "Page"
                    or set(page.attrib) - _PAGE_ATTRS
                    or len(page)
                    or (page.text or "").strip()
                    or (page.tail or "").strip()
                ):
                    raise ArchiveMetadataRenderError("unsupported_content", "Pages")
        elif node.tag not in _CI_FIELDS or node.attrib or len(node):
            raise ArchiveMetadataRenderError("unsupported_content", "ComicInfo")


def metron_simple_text(mi: ET.Element, tag: str) -> str | None:
    node = mi.find(tag)
    if node is None:
        return None
    if len(node) or node.attrib:
        raise ValueError("This value contains an XML annotation.")
    return descriptive_text(node.text or "")


def set_text(root: ET.Element, path: str, value: object) -> None:
    node = root.find(path)
    if node is not None and "id" in node.attrib and node.text != str(value):
        raise ArchiveMetadataRenderError("resource_metadata_change", path)
    if value is None or value == "":
        if node is not None:
            if node.attrib or len(node):
                raise ArchiveMetadataRenderError("unsupported_content", path)
            root.remove(node)
        return
    if node is None:
        node = ET.SubElement(root, path)
    node.text = str(value)


def _parts(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip()) if value else ()


_QUOTED_LISTS = {"Characters", "Teams", "Locations"}


def comicinfo_labels(path: str, values: tuple[str, ...]) -> str:
    if path not in _QUOTED_LISTS or not any("," in name for name in values):
        return ", ".join(values)
    return ", ".join(
        '"' + name.replace('"', '""') + '"' if "," in name or '"' in name else name
        for name in values
    )


def embedded_labels(root: ET.Element, path: str) -> tuple[str, ...]:
    if "/" not in path:
        text = root.findtext(path)
        if path in _QUOTED_LISTS and text and '"' in text:
            # Interpret only our canonical quoted form. Never merge legacy unquoted names.
            try:
                names = tuple(next(csv.reader([text], strict=True, skipinitialspace=True)))
                if any("," in n for n in names) and comicinfo_labels(path, names) == text:
                    return names
            except (csv.Error, StopIteration):
                pass
        return _parts(text)
    return tuple((n.text or "").strip() for n in root.findall(path))


def managed_list_sync_states(
    ci: ET.Element, mi: ET.Element, saved: MetadataValues, baseline: MetadataSnapshot | None
) -> dict[str, Literal["fill", "conflict"]]:
    """Only fill missing lists. Never merge rosters or infer resource IDs from names."""
    states: dict[str, Literal["fill", "conflict"]] = {}
    origins = baseline.origins if baseline else ()
    if baseline and baseline.independent_story_titles:
        try:
            stories = embedded_metron_titles(mi, METRON_TITLE_LISTS["story_titles"])
        except ValueError:
            states["story_titles"] = "conflict"
        else:
            if stories != (saved.story_titles or ()):
                states["story_titles"] = "conflict" if stories else "fill"
    for field in APPEARANCE_FIELDS:
        names = getattr(saved, field)
        if not names:
            continue
        ci_path, mi_path = LABEL_XML_PATHS[field]
        left, right = embedded_labels(ci, ci_path), embedded_labels(mi, mi_path)
        if (left and left != names) or (right and right != names):
            states[field] = "conflict"
        elif not left or not right:
            states[field] = "fill"
    # Older automatic LOCG imports recorded character-card labels as issue universes.
    # Keep them in the library without publishing them as confirmed issue metadata.
    if saved.universes and not any(
        o.field == "universes" and o.copied_from == "locg" and not o.user_override for o in origins
    ):
        try:
            worlds = embedded_universes(mi)
        except ValueError:
            states["universes"] = "conflict"
        else:
            if worlds is None:
                states["universes"] = "fill"
            elif worlds != saved.universes:
                states["universes"] = "conflict"
    return states


def set_reviewed_imprint(mi: ET.Element, value: str | None) -> None:
    publisher = mi.find("Publisher")
    if publisher is None:
        if value:
            raise ArchiveMetadataRenderError("publisher_required", "Imprint")
        return
    previous = publisher.find("Imprint")
    if previous is not None:
        if len(previous):
            raise ArchiveMetadataRenderError("unsupported_content", "Imprint")
        if value is not None and previous.text == value:
            return
        # The ID belongs to the old imprint, not to its replacement or its publisher.
        publisher.remove(previous)
    if value:
        ET.SubElement(publisher, "Imprint").text = value


def apply_issue_labels(
    ci: ET.Element, mi: ET.Element, ci_path: str, mi_path: str, values: tuple[str, ...]
) -> None:
    set_text(ci, ci_path, comicinfo_labels(ci_path, values))
    apply_metron_labels(mi, mi_path, values)


def project_genres(ci: ET.Element, mi: ET.Element, projection: GenreProjection) -> None:
    desired = projection.names or ()
    left = embedded_labels(ci, "Genre")
    right = embedded_labels(mi, "Genres/Genre")
    if left == right == desired:
        return
    if (
        left != right
        or left != (projection.previous or ())
        or (
            not projection.previous
            and (ci.find("Genre") is not None or mi.find("Genres") is not None)
        )
    ):
        raise ArchiveMetadataRenderError("library_value_conflict", "xml.Genre")
    apply_issue_labels(ci, mi, "Genre", "Genres/Genre", desired)


def apply_metron_labels(mi: ET.Element, mi_path: str, values: tuple[str, ...]) -> None:
    container = mi_path.split("/")[0]
    parent = mi.find(container)
    if parent is None:
        if not values:
            return
        parent = ET.SubElement(mi, container)
    _replace_list(mi, mi_path, values)
    if not len(parent) and not parent.attrib:
        mi.remove(parent)


def embedded_metron_titles(mi: ET.Element, path: str) -> tuple[str, ...]:
    group, entry = path.split("/")
    if len(mi.findall(group)) > 1:
        raise ValueError(f"{group} have multiple XML containers.")
    parent = mi.find(group)
    if parent is not None and (
        parent.attrib
        or (parent.text or "").strip()
        or any(
            node.tag != entry or len(node) or set(node.attrib) - {"id"} or (node.tail or "").strip()
            for node in parent
        )
    ):
        raise ValueError(f"{group} contain an XML annotation.")
    return embedded_labels(mi, path)


def embedded_prices(mi: ET.Element) -> tuple[IssuePriceEntry, ...] | str | None:
    groups = mi.findall("Prices")
    if not groups:
        return None
    parent = groups[0]
    if (
        len(groups) != 1
        or parent.attrib
        or (parent.text or "").strip()
        or any(
            n.tag != "Price" or set(n.attrib) - {"country"} or len(n) or (n.tail or "").strip()
            for n in parent
        )
    ):
        raise ValueError("Cover prices contain extra XML or an annotation.")
    if not len(parent):
        return None
    rows = [
        {"country": n.get("country", ""), "amount": (n.text or "").strip(" \t\r\n")} for n in parent
    ]
    try:
        return PRICE_LIST.validate_python(rows)
    except ValidationError:
        return "\n".join(
            f"{r['country'] or '(missing country)'} {r['amount'] or '(missing amount)'}"
            for r in rows
        )[:4096]


def price_sync_state(
    mi: ET.Element, prices: tuple[IssuePriceEntry, ...]
) -> Literal["fill", "conflict"] | None:
    try:
        embedded = embedded_prices(mi)
        if isinstance(embedded, str):
            return "conflict"
        expected = xml_price_keys(project_prices(prices, embedded))
    except ValueError:
        return "conflict"
    current = xml_price_keys(embedded or ())
    if current == expected:
        return None
    markets = {market for market, _ in current}
    if current < expected and not any(market in markets for market, _ in expected - current):
        return "fill"
    return "conflict"


def _only_price_values_invalid(mi: ET.Element) -> bool:
    try:
        if not isinstance(embedded_prices(mi), str):
            return False
    except ValueError:
        return False
    # Validate the entire document after substituting only the two editable scalar values.
    # This scratch tree is never returned. The real output still has to pass the full schema.
    probe = deepcopy(mi)
    for node in probe.findall("Prices/Price"):
        node.set("country", "US")
        node.text = "0"
    try:
        validate_metroninfo_xml(ET.tostring(probe, encoding="utf-8"))
    except MetadataXmlError:
        return False
    return True


def apply_prices(mi: ET.Element, entries: tuple[IssuePriceEntry, ...]) -> None:
    if any(not entry.country for entry in entries):
        raise ArchiveMetadataRenderError("invalid_choice", "Prices")
    parent = mi.find("Prices")
    if not entries:
        if parent is not None:
            mi.remove(parent)
        return
    if parent is None:
        parent = ET.SubElement(mi, "Prices")
    # Append missing markets without moving or reformatting existing XML rows.
    existing = embedded_prices(mi)
    if isinstance(existing, tuple) and xml_price_keys(existing) < xml_price_keys(entries):
        retained_keys = xml_price_keys(existing)
        for entry in entries:
            key = entry.country, Decimal(entry.amount)
            if retained_keys[key]:
                retained_keys[key] -= 1
            elif entry.country:
                ET.SubElement(parent, "Price", country=entry.country).text = entry.amount
        return
    # Reuse matching nodes in order, including repeated prices and their original XML whitespace.
    retained: defaultdict[tuple[str | None, str], deque[ET.Element]] = defaultdict(deque)
    for index, node in enumerate(list(parent)):
        literal = (node.text or "").strip(" \t\r\n")
        if isinstance(existing, tuple):
            literal = existing[index].xml_price().amount
        retained[node.get("country"), literal].append(node)
        parent.remove(node)
    for entry in entries:
        if not entry.country:
            raise ArchiveMetadataRenderError("invalid_choice", "Prices")
        matches = retained[entry.country, entry.amount]
        if matches:
            parent.append(matches.popleft())
        else:
            ET.SubElement(parent, "Price", country=entry.country).text = entry.amount


def _universe_pair(node: ET.Element) -> tuple[str, str | None]:
    return node.findtext("Name", "").strip(), node.findtext("Designation", "").strip() or None


def embedded_universes(mi: ET.Element) -> tuple[IssueUniverseEntry, ...] | str | None:
    parent = mi.find("Universes")
    if parent is None:
        return None
    if parent.attrib or any(
        n.tag != "Universe"
        or set(n.attrib) - {"id"}
        or any(c.tag not in {"Name", "Designation"} or c.attrib or len(c) for c in n)
        for n in parent
    ):
        raise ValueError("Universes contain an XML annotation.")
    pairs = [_universe_pair(n) for n in parent]
    if not pairs:
        return None
    try:
        return UNIVERSE_LIST.validate_python([{"name": n, "designation": d} for n, d in pairs])
    except ValidationError:
        # Show historical values without claiming that they are safe to adopt.
        return "\n".join(
            f"{n} (designation: {d})" if d else n or "(missing name)" for n, d in pairs
        )


def apply_universes(mi: ET.Element, entries: tuple[IssueUniverseEntry, ...]) -> None:
    parent = mi.find("Universes")
    if not entries:
        if parent is not None:
            mi.remove(parent)
        return
    if parent is None:
        parent = ET.SubElement(mi, "Universes")
    by_pair: defaultdict[tuple[str, str | None], list[ET.Element]] = defaultdict(list)
    for node in list(parent):
        by_pair[_universe_pair(node)].append(node)
        parent.remove(node)
    for entry in entries:
        retained = by_pair[entry.name, entry.designation]
        if len(retained) == 1:
            parent.append(retained[0])
            continue
        if any("id" in node.attrib for node in retained):
            raise ArchiveMetadataRenderError("ambiguous_list_id", "Universes")
        node = ET.SubElement(parent, "Universe")
        set_text(node, "Name", entry.name)
        set_text(node, "Designation", entry.designation)


SHARED_FIELD_LABELS = {
    "CommunityRating": "community rating",
    "Notes": "notes",
    "AgeRating": "age rating",
    "Genre": "genres",
    "Tags": "tags",
    "Characters": "characters",
    "Teams": "teams",
    "Locations": "locations",
    "Imprint": "imprint",
    "StoryArc": "story arcs and positions",
    "StoryArcNumber": "story-arc positions",
}
_LIST_FIELDS = tuple(LABEL_XML_PATHS.values())
_NON_GENRE_FIELDS = tuple(pair for pair in _LIST_FIELDS if pair != LABEL_XML_PATHS["genres"])
_SCALAR_FIELDS = (("Imprint", "Publisher/Imprint"), ("AgeRating", "AgeRating"))
_AGE_RATINGS = frozenset(
    {"Unknown", "Everyone", "Teen", "Teen Plus", "Mature", "Explicit", "Adult"}
)


def _shared_lists(
    ci: ET.Element, mi: ET.Element, genre_context: MetadataSnapshot | None
) -> tuple[tuple[str, str], ...]:
    """Keep equivalent native genre lists intact, including Metron resource IDs."""
    if genre_context is None or any(
        o.field == "genres" and o.user_override for o in genre_context.origins
    ):
        return _LIST_FIELDS
    raw = ci.findtext("Genre")
    nodes = mi.findall("Genres/Genre")
    if not raw or not nodes or len(ci.findall("Genre")) != 1 or len(mi.findall("Genres")) != 1:
        return _LIST_FIELDS
    left = tuple(part.strip() for part in raw.split(","))
    right = tuple((node.text or "").strip() for node in nodes)
    if left == right:
        return _LIST_FIELDS

    def names(labels: tuple[str, ...]) -> set[str]:
        return {genre_name(name) for name in labels}

    expected = names(right)
    ids = [node.attrib["id"] for node in nodes if "id" in node.attrib]
    if len(set(ids)) != len(ids):
        return _LIST_FIELDS
    for labels in (left, right, genre_context.values.genres or right):
        if (
            not selectable_labels(labels)
            or len(labels) != len(expected)
            or names(labels) != expected
        ):
            return _LIST_FIELDS
    return _NON_GENRE_FIELDS


def rating_sync_state(
    ci: ET.Element, mi: ET.Element, issue: MetadataSnapshot
) -> Literal["fill", "conflict"] | None:
    """Only add missing native labels. Removing a value needs a reviewed edit."""
    content = issue.values.content_rating
    rating = content.file_rating if content else None
    if not rating:
        return None
    current = ci.findtext("AgeRating"), mi.findtext("AgeRating")
    if rating is SharedAgeRating.ADULTS_ONLY and (
        not content or content.xml_choice != rating or current != rating.labels
    ):
        return "conflict"
    if current == rating.labels:
        return None
    if any(o.field == "age_rating" and o.user_override for o in issue.origins):
        return "conflict"
    for old, new in zip(current, rating.labels, strict=True):
        if old != new and (new is None or old not in (None, "", "Unknown")):
            return "conflict"
    return "fill"


def comicinfo_only_rating(ci: ET.Element, mi: ET.Element) -> ContentRating | None:
    """Keep publisher/regional wording without guessing a shared age threshold."""
    label = ci.findtext("AgeRating")
    if (
        label
        and label.casefold() in {"parental advisory", "ma15+", "teen 13+"}
        and mi.find("AgeRating") is None
    ):
        return ContentRating(label=label)
    return None


def shared_xml_choices(choices: FileMetadataChoices) -> SharedXmlChoices:
    result: SharedXmlChoices = {}
    for key, source in choices.items():
        if key.startswith("xml."):
            if source not in {"ComicInfo.xml", "MetronInfo.xml"}:
                raise ArchiveMetadataRenderError("invalid_choice", key.split(".")[1])
            result[cast("SharedXmlField", key)] = source
    return result


def review_preserved_fields(
    files: ArchiveMetadataFiles,
    choices: SharedXmlChoices,
    *,
    editor: bool = False,
    content_rating: ContentRating | None = None,
    approved_rating: SharedAgeRating | None = None,
    genre_context: MetadataSnapshot | None = None,
) -> list[FileMetadataConflict]:
    ci, mi = preserved_roots(files, allow_price_review=editor)
    return review_preserved_roots(
        ci,
        mi,
        choices,
        editor=editor,
        content_rating=content_rating,
        approved_rating=approved_rating,
        genre_context=genre_context,
    )


def _normalize_rating(ci: ET.Element, mi: ET.Element) -> None:
    left, right = ci.findtext("AgeRating"), mi.findtext("AgeRating")
    for root, value, other in ((ci, left, right), (mi, right, left)):
        if value and value.strip().casefold() == "unknown" and other in _AGE_RATINGS:
            set_text(
                root, "AgeRating", other if other.strip().casefold() != "unknown" else "Unknown"
            )


def _arc_values(
    ci: ET.Element, mi: ET.Element
) -> tuple[tuple[tuple[str, str | None], ...], tuple[tuple[str, str | None], ...]]:
    names, numbers = _arc_parts(ci.findtext("StoryArc")), _arc_parts(ci.findtext("StoryArcNumber"))
    if numbers and (
        len(numbers) != len(names)
        or any(len(n) > 10 or not n.isascii() or not n.isdecimal() or int(n) < 1 for n in numbers)
    ):
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArcNumber")
    left = tuple((name, str(int(numbers[i])) if numbers else None) for i, name in enumerate(names))
    right = tuple(
        ((a.findtext("Name") or "").strip(), a.findtext("Number")) for a in mi.findall("Arcs/Arc")
    )
    if any(not name or "," in name for name, _ in right):
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
    if any(
        n is not None and (len(n) > 10 or not n.isascii() or not n.isdecimal() or int(n) < 1)
        for _, n in right
    ):
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArcNumber")
    right = tuple(
        (name, str(int(number)) if number is not None else None) for name, number in right
    )
    return left, right


def _arc_parts(value: str | None) -> tuple[str, ...]:
    if not value or not value.strip():
        return ()
    parts = tuple(part.strip() for part in value.split(","))
    if not all(parts):
        # Dropping empty slots could assign a later position to a different arc.
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
    return parts


def editor_arc_value(
    root: ET.Element, *, comicinfo: bool
) -> tuple[IssueArcEntry, ...] | str | None:
    empty = ET.Element("empty")
    try:
        if not comicinfo:
            nodes = root.findall("Arcs/Arc")
            if len(nodes) > 128 or any(
                (name := a.findtext("Name") or "") != name.strip() for a in nodes
            ):
                raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
        pairs = _arc_values(root, empty)[0] if comicinfo else _arc_values(empty, root)[1]
        if not pairs:
            return None
        if len(pairs) > 128:
            raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
        return ARC_LIST.validate_python(
            [
                {"name": name, "position": int(pos) if pos is not None else None}
                for name, pos in pairs
            ]
        )
    except (ArchiveMetadataRenderError, ValidationError):
        if comicinfo:
            names = root.findtext("StoryArc") or "(none)"
            positions = root.findtext("StoryArcNumber") or "(none)"
            evidence = f"Names: {names}\nPositions: {positions}"
        else:
            evidence = "\n".join(
                f"{(a.findtext('Name') or '(unnamed)')[:501]} "
                f"(position: {(a.findtext('Number') or 'not set')[:20]})"
                for a in root.findall("Arcs/Arc")[:129]
            )
        return evidence[:4096] + (" [truncated]" if len(evidence) > 4096 else "")


def _replace_list(mi: ET.Element, path: str, values: tuple[str, ...]) -> None:
    def match_key(label: str) -> str:
        return genre_name(label) if path == "Genres/Genre" else label

    parent_tag, child_tag = path.split("/")
    parent = mi.find(parent_tag)
    assert parent is not None
    old = parent.findall(child_tag)
    matches_by_label: defaultdict[str, list[ET.Element]] = defaultdict(list)
    for node in old:
        matches_by_label[match_key((node.text or "").strip())].append(node)
    counts = Counter(map(match_key, values))
    for label, matches in matches_by_label.items():
        if any(len(node) for node in matches):
            raise ArchiveMetadataRenderError("unsupported_content", parent_tag)
        if path == "Genres/Genre" and len(matches) > 1 and counts[label] == 1:
            # A prior combine can leave an unannotated alias beside the native genre.
            identified = [node for node in matches if "id" in node.attrib]
            if (
                len(identified) == 1
                and len({(node.text or "").strip() for node in matches}) == len(matches)
                and all(
                    not node.attrib and not (node.tail or "").strip()
                    for node in matches
                    if node is not identified[0]
                )
            ):
                matches[:] = identified
        if (
            counts[label]
            and (len(matches) != 1 or counts[label] != 1)
            and any("id" in node.attrib for node in matches)
        ):
            raise ArchiveMetadataRenderError("ambiguous_list_id", parent_tag)
    for node in old:
        parent.remove(node)
    for value in values:
        matches = matches_by_label[match_key(value)]
        node = deepcopy(matches[0]) if len(matches) == 1 else ET.Element(child_tag)
        node.text = value
        parent.append(node)


def _choose_arcs(ci: ET.Element, mi: ET.Element, source: str) -> None:
    left, right = _arc_values(ci, mi)
    selected = left if source == "ComicInfo.xml" else right
    _set_arc_fields(ci, mi, selected, replace_metron=source == "ComicInfo.xml")


def _set_arc_fields(
    ci: ET.Element,
    mi: ET.Element,
    selected: tuple[tuple[str, str | None], ...],
    *,
    replace_metron: bool = True,
) -> None:
    set_text(ci, "StoryArc", ", ".join(name for name, _ in selected))
    set_text(
        ci,
        "StoryArcNumber",
        ", ".join(number or "" for _, number in selected)
        if all(number for _, number in selected)
        else None,
    )
    if replace_metron:
        parent = mi.find("Arcs")
        if parent is None:
            if not selected:
                return
            parent = ET.SubElement(mi, "Arcs")
        old = parent.findall("Arc")
        by_name: defaultdict[str, list[ET.Element]] = defaultdict(list)
        counts = Counter(name for name, _ in selected)
        for node in old:
            name = node.findtext("Name") or ""
            by_name[name].append(node)
            if any(child.tag not in {"Name", "Number"} or len(child) for child in node):
                raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
            parent.remove(node)
        for name, number in selected:
            matches = by_name[name]
            if (len(matches) > 1 or counts[name] > 1) and any("id" in m.attrib for m in matches):
                raise ArchiveMetadataRenderError("ambiguous_list_id", "Arcs")
            arc = deepcopy(matches[0]) if len(matches) == 1 else ET.Element("Arc")
            set_text(arc, "Name", name)
            set_text(arc, "Number", number)
            parent.append(arc)
        if not len(parent) and not parent.attrib:
            mi.remove(parent)


def apply_reviewed_arcs(ci: ET.Element, mi: ET.Element, entries: tuple[IssueArcEntry, ...]) -> None:
    _set_arc_fields(
        ci,
        mi,
        tuple((e.name, str(e.position) if e.position is not None else None) for e in entries),
    )


def review_preserved_roots(
    ci: ET.Element,
    mi: ET.Element,
    choices: SharedXmlChoices,
    *,
    editor: bool = False,
    preserve_tags: bool = False,
    content_rating: ContentRating | None = None,
    approved_rating: SharedAgeRating | None = None,
    genre_context: MetadataSnapshot | None = None,
) -> list[FileMetadataConflict]:
    if content_rating is None:
        _normalize_rating(ci, mi)
    conflicts: list[FileMetadataConflict] = []

    def review(field: str, left: str, right: str) -> str | None:
        key = cast("SharedXmlField", f"xml.{field}")
        selected = choices.get(key)
        if selected is not None and selected not in {"ComicInfo.xml", "MetronInfo.xml"}:
            raise ArchiveMetadataRenderError("invalid_choice", field)
        left_selectable = field != "AgeRating" or left in _AGE_RATINGS
        if selected == "ComicInfo.xml" and not left_selectable:
            raise ArchiveMetadataRenderError("invalid_choice", field)
        conflicts.append(
            FileMetadataConflict(
                key=key,
                label=SHARED_FIELD_LABELS[field].capitalize(),
                selected=selected,
                options=[
                    FileMetadataOption(
                        source="ComicInfo.xml", value=left, selectable=left_selectable
                    ),
                    FileMetadataOption(source="MetronInfo.xml", value=right),
                ],
                note=(
                    "This ComicInfo age rating is not supported by MetronInfo. "
                    "Choose the MetronInfo value or correct the source rating before retrying."
                )
                if not left_selectable
                else (
                    "Choose the embedded values to keep in both XML documents. "
                    "This does not change the library catalog."
                ),
            )
        )
        return selected

    for field, path in _shared_lists(ci, mi, genre_context):
        if preserve_tags and field == "Tags":
            continue
        left = embedded_labels(ci, field)
        right = tuple((n.text or "").strip() for n in mi.findall(path))
        if any(not value or ("," in value and field not in _QUOTED_LISTS) for value in right):
            key = cast("SharedXmlField", f"xml.{field}")
            if key not in choices:
                label = SHARED_FIELD_LABELS[field]
                conflicts.append(
                    FileMetadataConflict(
                        key=key,
                        label=label.capitalize(),
                        options=[],
                        note=f"These Metron {label} cannot be copied directly to ComicInfo. Open "
                        f"Edit metadata to enter the {label} to keep, one per line, or clear them.",
                    )
                )
                continue
            raise ArchiveMetadataRenderError("unsupported_content", field)
        if left and right and left != right:
            selected = review(field, comicinfo_labels(field, left), comicinfo_labels(field, right))
            if selected == "ComicInfo.xml":
                _replace_list(mi, path, left)
            elif selected == "MetronInfo.xml":
                set_text(ci, field, comicinfo_labels(field, right))
    for field, path in _SCALAR_FIELDS:
        left_text, right_text = ci.findtext(field), mi.findtext(path)
        if field == "AgeRating" and paired_rating(
            left_text, right_text, approved_rating, content_rating
        ):
            continue
        if field == "AgeRating" and left_text and left_text not in _AGE_RATINGS and not right_text:
            if "xml.AgeRating" in choices:
                raise ArchiveMetadataRenderError("invalid_choice", field)
            if (
                approved_rating is None
                and content_rating is not None
                and content_rating == comicinfo_only_rating(ci, mi)
            ):
                continue
            conflicts.append(
                FileMetadataConflict(
                    key="xml.AgeRating",
                    label="Age rating",
                    options=[
                        FileMetadataOption(
                            source="ComicInfo.xml", value=left_text, selectable=False
                        )
                    ],
                    note="This ComicInfo rating cannot be copied to MetronInfo. Open Edit metadata "
                    "on the issue and choose a shared rating or Clear value.",
                )
            )
            continue
        if left_text and right_text and left_text != right_text:
            selected = review(field, left_text, right_text)
            if selected == "ComicInfo.xml":
                if field == "Imprint":
                    set_reviewed_imprint(mi, left_text)
                    continue
                parent = mi.find(path.rsplit("/", 1)[0]) if "/" in path else mi
                node = mi.find(path)
                assert parent is not None and node is not None
                # A new value cannot inherit an unrelated embedded resource ID.
                parent.remove(node)
                ET.SubElement(parent, field).text = left_text
            elif selected == "MetronInfo.xml":
                set_text(ci, field, right_text)
    try:
        left_arcs, right_arcs = _arc_values(ci, mi)
    except ArchiveMetadataRenderError:
        if not editor:
            raise
        conflicts.append(
            FileMetadataConflict(
                key="xml.StoryArc",
                label="Embedded story arcs",
                options=[],
                note="Review arc names and their positions, or explicitly clear the embedded arcs.",
            )
        )
        left_arcs, right_arcs = (), ()
    if (
        left_arcs
        and right_arcs
        and (
            tuple(name for name, _ in left_arcs) != tuple(name for name, _ in right_arcs)
            or any(
                a is not None and b is not None and a != b
                for (_, a), (_, b) in zip(left_arcs, right_arcs, strict=True)
            )
        )
    ):

        def display(arcs: tuple[tuple[str, str | None], ...]) -> str:
            return "\n".join(
                f"{name} (position {number})" if number else name for name, number in arcs
            )

        selected = review("StoryArc", display(left_arcs), display(right_arcs))
        if selected is not None:
            _choose_arcs(ci, mi, selected)
    if set(choices) - {c.key for c in conflicts}:
        raise ArchiveMetadataRenderError("choices_changed")
    return conflicts


def coordinate_preserved_fields(
    ci: ET.Element,
    mi: ET.Element,
    choices: SharedXmlChoices | None = None,
    *,
    preserve_tags: bool = False,
    content_rating: ContentRating | None = None,
    approved_rating: SharedAgeRating | None = None,
    genre_context: MetadataSnapshot | None = None,
) -> None:
    """Build shared values from agreeing existing evidence, never attach identities."""
    for conflict in review_preserved_roots(
        ci,
        mi,
        choices or {},
        preserve_tags=preserve_tags,
        content_rating=content_rating,
        approved_rating=approved_rating,
        genre_context=genre_context,
    ):
        if conflict.selected is None:
            raise ArchiveMetadataRenderError("unreconciled_field", conflict.key.split(".")[1])
    for ci_tag, mi_path in _shared_lists(ci, mi, genre_context):
        if preserve_tags and ci_tag == "Tags":
            continue
        left = embedded_labels(ci, ci_tag)
        right = tuple((node.text or "").strip() for node in mi.findall(mi_path))
        if any(not value or ("," in value and ci_tag not in _QUOTED_LISTS) for value in right):
            raise ArchiveMetadataRenderError("unsupported_content", ci_tag)
        if left and right and left != right:
            raise ArchiveMetadataRenderError("unreconciled_field", ci_tag)
        values = right or left
        if values:
            set_text(ci, ci_tag, comicinfo_labels(ci_tag, values))
            if not right:
                parent_tag, child_tag = mi_path.split("/")
                parent = mi.find(parent_tag)
                if parent is None:
                    parent = ET.SubElement(mi, parent_tag)
                for value in values:
                    ET.SubElement(parent, child_tag).text = value
    for ci_tag, mi_path in _SCALAR_FIELDS:
        left_text, right_text = ci.findtext(ci_tag), mi.findtext(mi_path)
        if ci_tag == "AgeRating" and (
            content_rating is not None or paired_rating(left_text, right_text, approved_rating)
        ):
            continue  # Never mirror one format's native label into the other.
        if left_text and right_text and left_text != right_text:
            raise ArchiveMetadataRenderError("unreconciled_field", ci_tag)
        scalar = right_text or left_text
        if scalar:
            set_text(ci, ci_tag, scalar)
            if not right_text:
                if "/" in mi_path:
                    parent_tag, child_tag = mi_path.split("/")
                    parent = mi.find(parent_tag)
                    if parent is None:
                        raise ArchiveMetadataRenderError("publisher_required", ci_tag)
                    set_text(parent, child_tag, scalar)
                else:
                    set_text(mi, mi_path, scalar)
    _arcs(ci, mi)


def _arcs(ci: ET.Element, mi: ET.Element) -> None:
    names = _parts(ci.findtext("StoryArc"))
    numbers = _parts(ci.findtext("StoryArcNumber"))
    if numbers and (
        len(numbers) != len(names)
        or any(len(n) > 10 or not n.isascii() or not n.isdecimal() or int(n) < 1 for n in numbers)
    ):
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArcNumber")
    arcs = mi.findall("Arcs/Arc")
    right_names = tuple((arc.findtext("Name") or "").strip() for arc in arcs)
    right_numbers = tuple(arc.findtext("Number") for arc in arcs)
    if any(not name or "," in name for name in right_names):
        raise ArchiveMetadataRenderError("unsupported_content", "StoryArc")
    if names and right_names and names != right_names:
        raise ArchiveMetadataRenderError("unreconciled_field", "StoryArc")
    if (
        numbers
        and right_numbers
        and any(
            right is not None and int(left) != int(right)
            for left, right in zip(numbers, right_numbers, strict=True)
        )
    ):
        raise ArchiveMetadataRenderError("unreconciled_field", "StoryArcNumber")
    if right_names:
        set_text(ci, "StoryArc", ", ".join(right_names))
        if numbers:
            for arc, number in zip(arcs, numbers, strict=True):
                set_text(arc, "Number", int(number))
        elif all(right_numbers):
            set_text(
                ci,
                "StoryArcNumber",
                ", ".join(str(int(number)) for number in right_numbers if number is not None),
            )
    elif names:
        parent = mi.find("Arcs")
        if parent is None:
            parent = ET.SubElement(mi, "Arcs")
        for index, name in enumerate(names):
            arc = ET.SubElement(parent, "Arc")
            ET.SubElement(arc, "Name").text = name
            if numbers:
                ET.SubElement(arc, "Number").text = str(int(numbers[index]))

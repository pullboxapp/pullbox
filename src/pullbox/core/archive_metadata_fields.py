"""The credit-role overlap between ComicInfo and richer canonical metadata."""

from xml.etree import ElementTree as ET

from pullbox.schemas.metadata_credits import MetadataCredit, parse_credits

COMICINFO_ROLES = {
    "Writer": "writer",
    "Penciller": "penciller",
    "Inker": "inker",
    "Colorist": "colorist",
    "Letterer": "letterer",
    "CoverArtist": "cover",
    "Editor": "editor",
    "Translator": "translator",
}

ARCHIVE_FORMATS = {
    "standard": "Single Issue",
    "tpb": "Trade Paperback",
    "one_shot": "One-Shot",
    "annual": "Annual",
    "hardcover": "Hardcover",
    "omnibus": "Omnibus",
    "graphic_novel": "Graphic Novel",
}
COMICINFO_ONLY_FORMATS = frozenset({"special", "compendium", "deluxe", "volume"})


def archive_issue_title(value: str | None) -> str | None:
    """Match the XML readers' outer trim without turning a blank into a clear."""
    if not value:
        return value
    return value.strip() or value


def archive_language_code(value: str | None) -> str | None:
    """Both XML formats can share a two-letter code. Never truncate a locale."""
    if value and len(value) == 2 and value.isascii() and value.isalpha():
        return value.lower()
    return None


def normalize_comicinfo_aliases(root: ET.Element) -> None:
    """Normalize only known aliases in a parsed copy; retain duplicates for rejection."""
    aliases = {"Issue": "Number", "writer": "Writer"}
    for node in root:
        if isinstance(node.tag, str) and node.tag in aliases:
            node.tag = aliases[node.tag]


def archive_format_label(value: str | None) -> str | None:
    if value in COMICINFO_ONLY_FORMATS:
        return value.title()
    return ARCHIVE_FORMATS.get(value, value) if value is not None else None


def canonical_archive_format(value: str) -> str:
    """Normalize only the exact reversible labels our writer emits."""
    for canonical in (*ARCHIVE_FORMATS, *COMICINFO_ONLY_FORMATS):
        if archive_format_label(canonical) == value:
            return canonical
    return value


def comicinfo_credits(
    credits: tuple[MetadataCredit, ...],
    *,
    legacy_artist: bool = False,
    existing: tuple[MetadataCredit, ...] | None = None,
) -> tuple[MetadataCredit, ...]:
    """Project supported roles, without losing rich roles in the canonical record."""
    supported = set(COMICINFO_ROLES.values())
    if legacy_artist:
        supported.add("artist")
    # ComicInfo has no Assistant Editor field. Retain a name already billed under
    # Editor without adding it to comics that only credit it in MetronInfo.
    billed = {c.name for c in existing or () if "editor" in c.role.split(", ")}
    projected = []
    for credit in credits:
        roles = set(credit.role.split(", "))
        visible = roles & supported
        if "assistant editor" in roles and credit.name in billed:
            visible.add("editor")
        if "artist" in visible:
            visible.remove("artist")
            visible.add("penciller")
        if visible:
            projected.append({"name": credit.name, "role": ", ".join(sorted(visible))})
    return parse_credits(projected)


def cover_import_credits(
    credits: tuple[MetadataCredit, ...],
    *,
    original: bool,
    existing: tuple[MetadataCredit, ...] | None = None,
) -> tuple[MetadataCredit, ...]:
    """The old writer excluded cover contributors from Penciller and had no Translator."""
    projected = []
    for credit in credits:
        roles = set(credit.role.split(", "))
        if "cover" in roles:
            # Never invent a Penciller credit for a generic cover artist.
            roles.discard("artist")
            if original:
                roles.discard("penciller")
        if original:
            roles.discard("translator")
        projected.append(MetadataCredit(name=credit.name, role=", ".join(sorted(roles))))
    return comicinfo_credits(tuple(projected), legacy_artist=True, existing=existing)


def retained_inker(
    existing: tuple[MetadataCredit, ...], credits: tuple[MetadataCredit, ...]
) -> str | None:
    """Recognize one more-specific billing, never infer an Inker from Artist."""
    # ComicInfo cannot bill these standalone roles. Keep mixed roles in the
    # comparison and the full credit list in both the library and MetronInfo.
    credits = tuple(c for c in credits if c.role not in {"production", "other"})
    if len(existing) != len(credits):
        return None
    name = None
    for billed, saved in zip(existing, credits, strict=True):
        if billed.name != saved.name or "," in saved.name:
            return None
        if billed.role == saved.role:
            if {"inker", "penciller"} & set(billed.role.split(", ")):
                return None
            continue
        if (
            name is not None
            or saved.role != "artist, cover"
            or billed.role != "cover, inker, penciller"
        ):
            return None
        name = billed.name
    return name


def comicinfo_credits_match(
    existing: tuple[MetadataCredit, ...],
    credits: tuple[MetadataCredit, ...],
    *,
    legacy_artist: bool,
    unpaired: bool = False,
) -> bool:
    if existing == comicinfo_credits(credits, legacy_artist=legacy_artist, existing=existing):
        return True
    return legacy_artist and (
        existing == cover_import_credits(credits, original=unpaired, existing=existing)
        or retained_inker(existing, credits) is not None
    )

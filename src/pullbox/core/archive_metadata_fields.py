"""The credit-role overlap between ComicInfo and richer canonical metadata."""

from xml.etree import ElementTree as ET

from pullbox.core.languages import language_code
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.schemas.metadata_credits import MetadataCredit, parse_credits

COMICINFO_ALIASES = {"Issue": "Number", "writer": "Writer"}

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
# Historical ComicInfo spellings are not Metron labels or library classifications.
COMICINFO_FORMAT_ALIASES = {"TPB": "tpb", "Trade Paper Back": "tpb", "One Shot": "one_shot"}


def archive_issue_identities(
    identities: tuple[ExternalIdentityRef, ...],
) -> tuple[ExternalIdentityRef, ...]:
    """MetronInfo treats LOCG IDs as release references, not canonical issue IDs."""
    return tuple(ref for ref in identities if ref.namespace is not IdentityNamespace.LOCG)


def archive_issue_title(value: str | None) -> str | None:
    """Match the XML readers' outer trim without turning a blank into a clear."""
    if not value:
        return value
    return value.strip() or value


archive_language_code = language_code


def plain_comicinfo_field(node: ET.Element) -> bool:
    return bool(
        not node.attrib
        and not len(node)
        and not (node.tail or "").strip()
        and (node.text or "").strip()
    )


def normalize_comicinfo_aliases(root: ET.Element) -> None:
    """Collapse only one identical alias/canonical pair; leave ambiguity detectable."""
    for alias, canonical in COMICINFO_ALIASES.items():
        aliases = root.findall(alias)
        if not aliases:
            continue
        fields = root.findall(canonical)
        if (
            len(aliases) == len(fields) == 1
            and plain_comicinfo_field(aliases[0])
            and plain_comicinfo_field(fields[0])
            and aliases[0].text == fields[0].text
        ):
            root.remove(aliases[0])
        else:
            for node in aliases:
                node.tag = canonical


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


_COVER_ART_ROLES = frozenset(
    {
        "cover artist",
        "cover colorist",
        "cover colourist",
        "cover inker",
        "cover penciller",
        "cover penciler",
    }
)


# ComicInfo has one Editor field. Only retain these specialized credits
# there when the file already bills that exact person as an editor.
RETAINED_EDITOR_ROLES = frozenset({"assistant editor", "associate editor", "group editor"})

_XML_ROLE_ALIASES = {
    "design": "designer",
    "editor-in-chief": "editor in chief",
    "editorial assistant": "assistant editor",
    "senior group editor": "group editor",
    "design & production": "designer, production",
}


def xml_credit_role(role: str) -> str:
    """Use schema spellings without inferring an interior role from cover art."""
    return "cover" if role in _COVER_ART_ROLES else _XML_ROLE_ALIASES.get(role, role)


def xml_role_labels() -> dict[str, str]:
    """Use the same vocabulary for the editor and the file writer."""
    return {role: xml_credit_role(role).title() for role in (*_XML_ROLE_ALIASES, *_COVER_ART_ROLES)}


def xml_credits(credits: tuple[MetadataCredit, ...]) -> tuple[MetadataCredit, ...]:
    """MetronInfo allows a byline without roles. Never invent a fallback role."""
    result = []
    supported = metron_credit_roles()
    for credit in credits:
        roles = credit.role.split(", ")
        projected = [
            label
            for role in roles
            for label in xml_credit_role(role).split(", ")
            if label.title() in supported
        ]
        if roles == projected:
            result.append(credit)
        else:
            result.append(MetadataCredit(name=credit.name, role=", ".join(projected)))
    return tuple(result)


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
    billed = {c.name for c in existing or () if "editor" in c.role.split(", ")}
    projected = []
    for credit in xml_credits(credits):
        roles = set(credit.role.split(", "))
        visible = roles & supported
        if roles & RETAINED_EDITOR_ROLES and credit.name in billed:
            visible.add("editor")
        if "artist" in visible:
            visible.remove("artist")
            visible.add("penciller")
        if visible:
            projected.append({"name": credit.name, "role": ", ".join(sorted(visible))})
    return parse_credits(projected)


def distinct_penciller_billing(billing: str, names: list[str]) -> str | None:
    """Keep the first billing of each exact name, never infer a name from fragments."""
    parts = [part.strip() for part in billing.split(",")]
    distinct = list(dict.fromkeys(parts))
    if len(distinct) == len(parts) or sorted(distinct) != sorted(names):
        return None
    folded = {name.casefold().rstrip(".") for name in distinct}
    if len(folded) != len(distinct) or folded & {"jr", "sr", "ii", "iii", "iv", "v"}:
        return None
    return ", ".join(distinct)


def cover_import_credits(
    credits: tuple[MetadataCredit, ...],
    *,
    original: bool,
    existing: tuple[MetadataCredit, ...] | None = None,
) -> tuple[MetadataCredit, ...]:
    """The old writer excluded cover contributors from Penciller and had no Translator."""
    projected = []
    for credit in xml_credits(credits):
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

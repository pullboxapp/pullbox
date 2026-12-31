"""Recognize a complete Summary without rewriting or merging prose."""

import re
from datetime import UTC, datetime

from pullbox.schemas.issue_metadata_editor import IssueMetadataEdit
from pullbox.schemas.metadata_snapshot import (
    EmbeddedDocument,
    FieldOrigin,
    MetadataSnapshot,
    field_domain,
)
from pullbox.services.issue_number_consolidation import pending
from pullbox.services.metadata_series_refresh_state import RefreshEntityState

_APOSTROPHE = re.compile(r"(?<=[^\W\d_])\u2019(?=[^\W\d_])")
_ELLIPSIS = re.compile(r"(?<![.\u2026])\.\.\.(?![.\u2026])")
_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})
_WORD_DASH = re.compile(r"(?<=[^\W\d_])\u2013(?=[^\W\d_]| )")
_STRAY_SEMICOLON = re.compile(r"(?<=[^\W\d_])';(?=s\b)")
_SPACED_DASH = re.compile(r"(?<=[^\W\d_]) \u2014 (?=[^\W\d_])")
_LEGACY = re.compile(r"\n\nLEGACY #([1-9][0-9]{0,8})\Z", re.IGNORECASE | re.ASCII)
_SEPARATOR = re.compile(
    r"(?:(?<=[!?\u2026])|(?<=[a-z]{2}\.))(?: (?=[A-Z])|\n\n(?=[^\W\d_]))"
    r"|(?<=\u2014) | (?=\u2014)"
)
_LIBRARY_GAP = re.compile(
    r"(?:(?<=[!?])|(?<=[a-zA-Z]{2}\.)) (?=[A-Z])"
    r"|(?<=\u2026) (?=[^\W\d_])"
    r"|(?<=[.!?\u2026])\n\n(?=[^\W\d_])"
    r"""|(?<=[.!?\u2026]["')])\n\n(?=[^\W\d_])"""
    r"|(?<=\u2014) | (?=\u2014)"
)


_PROVIDER_GAP = re.compile(r"(?<=[^\W\d_]\u2026)\n\n\u2026(?=[^\W\d_])|" + _LIBRARY_GAP.pattern)


def _typography(text: str) -> str:
    # Comparison only. Never write a reconstructed or punctuation-stripped summary.
    plain = _APOSTROPHE.sub("'", text).replace("\u00a0", " ")
    return re.sub("\u2014 +", "\u2014 ", _ELLIPSIS.sub("\u2026", plain))


def _preference(text: str) -> tuple[int, int]:
    return -text.count("\u00a0"), text.count("\u2019") + text.count("\u2026")


def restores_summary(candidate: str, *others: str | None, from_library: bool = False) -> bool:
    """Compare each complete text, including a verified provider's library synopsis."""

    def normalized(value: str) -> str:
        text = _typography(value).translate(_QUOTES)
        text = text.replace(" - ", " \u2014 ").replace(" \u2013 ", " \u2014 ")
        return _WORD_DASH.sub("-", text)

    rich = normalized(candidate)
    if not candidate or not any(doc and doc != candidate for doc in others):
        return False
    for doc in others:
        if not doc:
            continue
        flat = normalized(doc)
        if from_library:
            # A verified original can repair file defects, never the reverse.
            flat = _STRAY_SEMICOLON.sub("'", flat)
            flat = _SPACED_DASH.sub("\u2014", flat)
        if rich != flat and not _restores_formatting(
            rich, flat, verified=True, from_library=from_library
        ):
            return False
    return True


def summary_legacy_number(member: RefreshEntityState) -> str | None:
    """Only the final, standalone label of a verified saved synopsis is evidence."""
    from pullbox.services.managed_appearance_sync import provider_managed

    values, baseline = member.values, member.baseline
    text = values.description
    if not text or not (match := _LEGACY.search(text)):
        return None
    body = text[: match.start()]
    number = match[1]
    if (
        not body.strip()
        or re.search(r"\blegacy\s*#", body, re.IGNORECASE)
        or not values.issue_number_text
        or number == values.issue_number_text
        or values.alternative_number not in (None, number)
        or pending(values, baseline)
        or "alternative_number" in member.overrides
        or not baseline
        or any(o.field == "alternative_number" and o.user_override for o in baseline.origins)
        or not provider_managed(baseline, member, "description")
    ):
        return None
    return number


def restores_library_summary(
    member: RefreshEntityState,
    comicinfo: str | None,
    metroninfo: str | None,
    embedded_number: str | None,
    number_edit: IssueMetadataEdit | None = None,
) -> bool:
    """Allow adding an intact label from the library, never stripping one from a file."""
    text = member.values.description
    if not text:
        return False
    if restores_summary(text, comicinfo, metroninfo, from_library=True):
        return True
    number = summary_legacy_number(member)
    if not number or embedded_number not in (None, number):
        return False
    if number_edit is not None:
        chosen = {
            "custom": number_edit.value,
            "library": member.values.alternative_number,
            "MetronInfo.xml": embedded_number,
        }.get(number_edit.source)
        if chosen != number:
            return False
    body, _, label = text.rpartition("\n\n")
    return all(
        not doc
        or doc in (body, text)
        or restores_summary(text if doc.endswith("\n\n" + label) else body, doc)
        for doc in (comicinfo, metroninfo)
    )


def _restores_formatting(
    rich: str, flat: str, *, verified: bool = False, from_library: bool = False
) -> bool:
    if len(rich) <= len(flat):
        return False
    # Only a verified library/file pair may restore a flattened paragraph
    # from a single space. Never remove or move an existing line break.
    start = cursor = 0
    gaps = _PROVIDER_GAP if from_library else _LIBRARY_GAP if verified else _SEPARATOR
    for gap in gaps.finditer(rich):
        part = rich[start : gap.start()]
        if not flat.startswith(part, cursor):
            return False
        cursor += len(part)
        if flat.startswith(gap[0], cursor):
            cursor += len(gap[0])
        elif gap[0] == "\n\n\u2026":
            if not flat.startswith(" ", cursor):
                return False
            cursor += 1
        elif verified and gap[0] == "\n\n" and flat.startswith(" ", cursor):
            cursor += 1
        start = gap.end()
    return rich[start:] == flat[cursor:]


def collection_summary_source(
    library: str | None, comicinfo: str | None, metroninfo: str | None
) -> EmbeddedDocument | None:
    """Keep a verbatim synopsis with an appended list, never choose by length alone."""
    if not library:
        return None
    candidates = {v for v in (comicinfo, metroninfo) if v and v != library}
    if len(candidates) != 1:
        return None
    full = candidates.pop()
    if not full.startswith(library) or not re.fullmatch(
        r"\s+Collect(?:ing|s)\s+[^#<>\n]*#\d[^<>\n]*", full[len(library) :]
    ):
        return None
    return "ComicInfo.xml" if full == comicinfo else "MetronInfo.xml"


def summary_source(
    library: str | None, comicinfo: str | None, metroninfo: str | None, *, verified: bool = False
) -> EmbeddedDocument | None:
    if source := collection_summary_source(library, comicinfo, metroninfo):
        return source
    if verified and library:
        if restores_summary(library, comicinfo, metroninfo, from_library=True):
            return None
        if comicinfo and restores_summary(comicinfo, library, metroninfo):
            return "ComicInfo.xml"
        if metroninfo and restores_summary(metroninfo, library, comicinfo):
            return "MetronInfo.xml"
    if not comicinfo or not metroninfo or comicinfo == metroninfo:
        return None
    if library and library not in (comicinfo, metroninfo):
        return None
    ci, mi = _typography(comicinfo), _typography(metroninfo)
    if ci == mi:
        if _preference(metroninfo) > _preference(comicinfo):
            return "MetronInfo.xml"
        return "ComicInfo.xml"
    if _restores_formatting(mi, ci):
        return "MetronInfo.xml"
    if _restores_formatting(ci, mi):
        return "ComicInfo.xml"
    return None


def reconcile_summary(
    member: RefreshEntityState,
    issue: MetadataSnapshot,
    comicinfo: str | None,
    metroninfo: str | None,
    *,
    verified: bool = False,
) -> MetadataSnapshot | None:
    if "description" in member.overrides or any(
        o.field == "description" and o.user_override for o in issue.origins
    ):
        return None
    source = summary_source(member.values.description, comicinfo, metroninfo, verified=verified)
    if not source:
        return None
    value = comicinfo if source == "ComicInfo.xml" else metroninfo
    if issue.values.description == value:
        return issue
    origin = FieldOrigin(
        field="description",
        domain=field_domain(issue.entity_kind, "description"),
        observed_at=datetime.now(UTC),
        embedded_documents=(source,),
    )
    return issue.model_copy(
        update={
            "values": issue.values.model_copy(update={"description": value}),
            "origins": (*(o for o in issue.origins if o.field != "description"), origin),
        }
    )

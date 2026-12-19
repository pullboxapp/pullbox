"""Recognize a complete embedded Summary without rewriting or merging prose."""

import re
from datetime import UTC, datetime

from pullbox.schemas.metadata_snapshot import (
    EmbeddedDocument,
    FieldOrigin,
    MetadataSnapshot,
    field_domain,
)
from pullbox.services.metadata_series_refresh_state import RefreshEntityState

_APOSTROPHE = re.compile(r"(?<=[^\W\d_])\u2019(?=[^\W\d_])")
_ELLIPSIS = re.compile(r"(?<![.\u2026])\.\.\.(?![.\u2026])")
_SEPARATOR = re.compile(
    r"(?:(?<=[!?\u2026])|(?<=[a-z]{2}\.))(?: (?=[A-Z])|\n\n(?=[^\W\d_]))"
    r"|(?<=\u2014) | (?=\u2014)"
)


def _typography(text: str) -> str:
    # Comparison only. Never write a reconstructed or punctuation-stripped summary.
    plain = _APOSTROPHE.sub("'", text).replace("\u00a0", " ")
    return re.sub("\u2014 +", "\u2014 ", _ELLIPSIS.sub("\u2026", plain))


def _preference(text: str) -> tuple[int, int]:
    return -text.count("\u00a0"), text.count("\u2019") + text.count("\u2026")


def _restores_formatting(rich: str, flat: str) -> bool:
    if len(rich) <= len(flat):
        return False
    # Only skip omitted separators. Even an existing single space may not
    # be replaced by a paragraph break, or a break moved to another sentence.
    start = cursor = 0
    for gap in _SEPARATOR.finditer(rich):
        part = rich[start : gap.start()]
        if not flat.startswith(part, cursor):
            return False
        cursor += len(part)
        if flat.startswith(gap[0], cursor):
            cursor += len(gap[0])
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
    library: str | None, comicinfo: str | None, metroninfo: str | None
) -> EmbeddedDocument | None:
    if source := collection_summary_source(library, comicinfo, metroninfo):
        return source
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
) -> MetadataSnapshot | None:
    if "description" in member.overrides or any(
        o.field == "description" and o.user_override for o in issue.origins
    ):
        return None
    source = summary_source(member.values.description, comicinfo, metroninfo)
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

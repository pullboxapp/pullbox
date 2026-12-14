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
_SEPARATOR = re.compile(r"(?:(?<=[!?])|(?<=\.\.\.)|(?<=[a-z]{2}\.))(?: (?=[A-Z])|\n\n(?=[^\W\d_]))")


def _restores_formatting(rich: str, flat: str) -> bool:
    if len(rich) == len(flat):
        return _APOSTROPHE.sub("'", rich) == flat
    if len(rich) < len(flat):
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


def summary_source(
    library: str | None, comicinfo: str | None, metroninfo: str | None
) -> EmbeddedDocument | None:
    if not comicinfo or not metroninfo or comicinfo == metroninfo:
        return None
    if library and library not in (comicinfo, metroninfo):
        return None
    if _restores_formatting(metroninfo, comicinfo):
        return "MetronInfo.xml"
    if _restores_formatting(comicinfo, metroninfo):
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

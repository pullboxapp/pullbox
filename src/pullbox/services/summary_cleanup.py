"""Optional two-field drafts. Never authorize an automatic archive repair."""

import re

from pullbox.core.issue_notes import document_notes, safe_notes_prose
from pullbox.schemas.issue_file_metadata import SummaryCleanup
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorField
from pullbox.services.archive_metadata_links import DocumentLinks
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.summary_sync import summary_source

_HEADING = re.compile(r"MINISERIES (?:PREMIERE|FINALE)(?=\s|[A-Z][a-z])")
_COVERS = re.compile(
    r"List of covers and their creators:\s*Cover\s*Cover Names\s*Creator\(s\)\s*Sidebar Location"
)
_TAGGER = re.compile(
    r"(Tagged with [^\n]{0,100}ComicTagger [\d.]+ using info from Comic Vine on "
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\. +\[(?:Issue ID |CVDB)([1-9]\d{0,18})\])\n\n"
    r"(https://comicvine\.gamespot\.com/[\w-]+/4000-\2/)"
)


def suggest_summary_cleanup(
    library: str,
    notes: IssueMetadataEditorField,
    archive: ArchiveMetadataReconciliation,
    comicvine_id: int | None,
) -> SummaryCleanup | None:
    left = archive.comicinfo.issue.description
    right = archive.metroninfo.issue.description
    if (
        not left
        or not right
        or (library and library not in (left, right))
        or not notes.editable
        or notes.overridden
        or notes.reset_only
        or archive.identity_conflicts
    ):
        return None

    url = None
    if heading := _HEADING.match(left):
        extra = heading[0]
        left = left[heading.end() :].lstrip()
    elif covers := _COVERS.search(left):
        extra = left[covers.start() :]
        left = left[: covers.start()].rstrip()
    else:
        body, sep, tail = right.rpartition("\n\nTagged with ")
        if not sep or not (match := _TAGGER.fullmatch("Tagged with " + tail)):
            return None
        extra, issue_id, url = match.groups()
        if str(comicvine_id) != issue_id:
            return None
        # CVDB is a machine-readable link in Notes. Keep the attribution and
        # number as prose, never introduce a second identity marker.
        marker = f"[CVDB{issue_id}]"
        if extra.endswith(marker):
            extra = extra.removesuffix(marker) + f"[Issue ID {issue_id}]"
        right = body.rstrip()

    # Removing the known supplement must leave agreeing story text, never
    # two competing versions of it. Keep the best complete paragraph layout.
    source = summary_source(None, left, right)
    if not left or not right or (left != right and not source):
        return None
    summary = right if source == "MetronInfo.xml" else left
    ci, mi = preserved_roots(archive.files)
    if url and (
        url not in DocumentLinks.read(ci, mi).pinned_ci
        or url not in [node.text for node in mi.findall("URLs/URL")]
    ):
        return None
    documents = (document_notes(ci), document_notes(mi))
    existing = {v for v in (notes.current, *(doc.prose for doc in documents)) if v}
    if len(existing) > 1:
        return None
    previous = next(iter(existing), "")
    if extra in previous.split("\n\n"):
        return None
    proposed = f"{previous}\n\n{extra}" if previous else extra
    if not safe_notes_prose(proposed):
        return None
    for doc in documents:
        doc.replace(proposed)  # Reserve space for this document's protected ID suffix.
    return SummaryCleanup(summary=summary, notes=proposed, retained_url=url)

"""Optional two-field drafts. Never authorize an automatic archive repair."""

import re

from pullbox.core.issue_notes import (
    NOTES_LIMIT,
    document_notes,
    safe_notes_prose,
    with_note_markers,
)
from pullbox.schemas.issue_file_metadata import SummaryCleanup
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorField
from pullbox.services.archive_metadata_links import DocumentLinks
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.summary_sync import restores_summary, summary_source

_HEADING = re.compile(
    r"(?:MINISERIES (?:PREMIERE|FINALE)!?|ENTER: [A-Z][A-Z0-9 '&.-]{1,80}!)(?=\s|[A-Z][a-z])"
)
_FINALE = re.compile(r"(?<=[.!?\u2026\s])(?:Mini)?Series (?:premiere|finale)!\Z", re.I)
_PROMO = re.compile(r"Don't miss (?:the |this )[^.!?\n]{0,80}final chapter of [^!\n]{1,100}!\s+")
_BYLINE = re.compile(
    r"(?:Writer/artist|Written by|Art by|Illustrated by|Cover by|Colors by|Letters by) [A-Z]\w"
)
_COVERS = re.compile(
    r"List of covers and their creators:\s*Cover\s*Cover Names\s*Creator\(s\)\s*Sidebar Location"
)
_COVER_CREDIT = re.compile(r"Cover ([A-Z])\s+[-\u2013\u2014]\s+")
_TITLE_BODY_DASH = re.compile(r"(?<=[^\W\d_])\u2014(?=[^\W\d_])")
_TAGGER = re.compile(
    r"(Tagged with [^\n]{0,100}ComicTagger [\d.]+ using info from Comic Vine on "
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\. +\[(?:Issue ID |CVDB)([1-9]\d{0,18})\])\n\n"
    r"(https://comicvine\.gamespot\.com/[\w-]+/4000-\2/)"
)


def _supplement(text: str) -> tuple[str, str] | None:
    """Return a candidate boundary, not permission to discard the separated text."""
    if (covers := _COVERS.search(text)) and text[covers.end() :].strip():
        return text[: covers.start()].rstrip(), text[covers.start() :]
    if (first := _COVER_CREDIT.search(text)) and text[: first.start()].endswith(
        (".", "!", "?", "\u2026", "\n", " ")
    ):
        # Scraped lists can run the credits and the next cover label together.
        tail = text[first.start() :]
        entries = _COVER_CREDIT.split(tail)
        letters, names = entries[1::2], entries[2::2]
        if letters[:2] == ["A", "B"] and all(
            name.strip() and re.fullmatch(r"[\w ,&'\u2019/\-\n]+", re.sub(r"\b[A-Z]\.", "", name))
            for name in names
        ):
            return text[: first.start()].rstrip(), tail
    if heading := _HEADING.match(text):
        return text[heading.end() :].lstrip(), heading[0]
    if finale := _FINALE.search(text):
        return text[: finale.start()].rstrip(), finale[0]
    body, sep, last = text.rpartition("\n\n")
    if sep and _BYLINE.match(last):
        return body, last
    if (
        sep
        and re.match(r"The (?:exciting |thrilling )?conclusion to ", last)
        and (intro := _PROMO.match(body))
    ):
        return body[intro.end() :], f"{intro[0].rstrip()}\n\n{last}"
    return None


def _agreeing_summary(body: str, others: list[str], verified: bool) -> str | None:
    # Every available version must agree. Prefer an intact library or XML value
    # over a derived substring, but never lose the only complete paragraph layout.
    if not body or not others:
        return None
    if not verified:
        other = others[0]
        if body == other:
            return other
        source = summary_source(None, body, other)
        if not source:
            return None
        return other if source == "MetronInfo.xml" else body
    versions = [*others, body]
    for candidate in versions:
        if all(candidate == text or restores_summary(candidate, text) for text in versions):
            return candidate
    return None


def suggest_summary_cleanup(
    library: str,
    notes: IssueMetadataEditorField,
    archive: ArchiveMetadataReconciliation,
    comicvine_id: int | None,
    *,
    comicvine_markers: tuple[str, ...] = (),
    verified: bool = False,
    issue_title: str | None = None,
) -> SummaryCleanup | None:
    left = archive.comicinfo.issue.description
    right = archive.metroninfo.issue.description
    if (
        (not verified and (not left or not right or (library and library not in (left, right))))
        or not notes.editable
        or notes.overridden
        or notes.reset_only
        or archive.identity_conflicts
    ):
        return None

    texts = list(dict.fromkeys(t for t in (library, left, right) if t))
    if len(texts) < 2:
        return None
    for text in texts:
        url = None
        body, sep, tail = text.rpartition("\n\nTagged with ")
        if sep:
            match = _TAGGER.fullmatch("Tagged with " + tail)
            if not match or str(comicvine_id) != match[2]:
                return None
            extra, issue_id, url = match.groups()
            # Keep the attribution without adding a second machine-readable ID.
            extra = extra.replace(f"[CVDB{issue_id}]", f"[Issue ID {issue_id}]")
            body = body.rstrip()
        elif (
            verified
            and text == library
            and issue_title
            and "\n" not in issue_title
            and text.startswith(issue_title + "\n\n")
        ):
            body = text[len(issue_title) + 2 :]
            if not body.strip() or issue_title in body.split("\n\n"):
                return None
            # Allow a word dash substitution only in this optional comparison.
            # Keep the saved body verbatim, including all its paragraph breaks.
            compare = _TITLE_BODY_DASH.sub("-", body)
            if not all(
                compare == other or restores_summary(compare, other)
                for other in (_TITLE_BODY_DASH.sub("-", t) for t in texts if t != text)
            ):
                return None
            summary, extra = body, issue_title
            break
        elif split := _supplement(text):
            body, extra = split
        else:
            continue
        if agreed := _agreeing_summary(body, [t for t in texts if t != text], verified):
            summary = agreed
            break
    else:
        return None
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
    if re.search(r"\blegacy\s*#", extra, re.I) or set(previous.split("\n\n")).intersection(
        extra.split("\n\n")
    ):
        return None
    proposed = f"{previous}\n\n{extra}" if previous else extra
    if not safe_notes_prose(proposed):
        return None
    # The XML writer may also append verified IDs that are not in the file yet.
    ci_notes = documents[0].replace(proposed) or ""
    if len(with_note_markers(ci_notes, comicvine_markers)) > NOTES_LIMIT:
        return None
    documents[1].replace(proposed)
    return SummaryCleanup(summary=summary, notes=proposed, retained_url=url)

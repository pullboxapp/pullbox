"""A cleanup suggestion needs a second copy of the complete synopsis."""

import pytest

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.schemas.issue_file_metadata import FileMetadataConflict, FileMetadataOption
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.issue_sync_choices import suggest_sync_choices

TABLE = (
    "List of covers and their creators:CoverCover NamesCreator(s)Sidebar LocationACover AAlex Ray"
)
BYLINE = "Writer/artist Alex Ray returns for this four-part adventure!"
COVERS = "Cover A - Ann Jones, Van LeeCover B - Jo King"


@pytest.mark.parametrize(
    ("library", "ci", "mi", "body", "extra"),
    [
        ("Hello! Next.", "Hello!Next." + TABLE, None, "Hello! Next.", TABLE),
        ("The end...", "The end\u2026" + COVERS, None, "The end...", COVERS),
        ("Done.\n\n" + BYLINE, "Done.", "Done.", "Done.", BYLINE),
        ("Done!", "Done!Series finale!", None, "Done!", "Series finale!"),
        ("ENTER: THE DAWN! A fight.", "A fight.", "A fight.", "A fight.", "ENTER: THE DAWN!"),
        ("Done.", "Done.", "Done.\n\nWritten by Jo King.", "Done.", "Written by Jo King."),
        ("MINISERIES PREMIERE\n\nDone.", "Done.", None, "Done.", "MINISERIES PREMIERE"),
        (
            "Don't miss the thrilling final chapter of Example! Done.\n\n"
            "The exciting conclusion to Example starts here!",
            "Done.",
            None,
            "Done.",
            "Don't miss the thrilling final chapter of Example!\n\n"
            "The exciting conclusion to Example starts here!",
        ),
    ],
)
def test_summary_supplements_require_choice_and_keep_notes(library, ci, mi, body, extra):
    conflict = cleanup_offer(library, ci, mi)
    assert not conflict.fill_source and not conflict.selected
    assert conflict.summary_cleanup is not None
    assert conflict.summary_cleanup.summary == body
    assert conflict.summary_cleanup.notes == "My note.\n\n" + extra


@pytest.mark.parametrize(
    ("library", "ci", "mi", "verified"),
    [
        ("Same.", "Same." + TABLE, None, False),
        ("Same.", "Other." + TABLE, None, True),
        ("Same.", "Same." + TABLE, "Different.", True),
        ("Same.", "Same." + TABLE, "Same.\n\n" + BYLINE, True),
        ("Same.", "Same!Series finale!", None, True),
        ("Same.", "Same. Cover A - a plot point.", None, True),
        ("Same.", "Same. " + COVERS + ". An ending.", None, True),
        ("Same.", "Same.\n\nWriter meets a friend.", None, True),
        ("Same.", "Same.\n\nAnother paragraph.", None, True),
        ("Same.", "A TITLE! Same.", None, True),
        ("Same.", "Same.\n\nLEGACY #100", None, True),
        ("Same.", "Same." + TABLE + " [CVDB999]", None, True),
        ("Same.", "Same." + TABLE + "\n\nLEGACY #281", None, True),
        ("Same.", "Same.\n\nWritten by Jo King.", None, True),
    ],
)
def test_no_cleanup_for_ambiguous_or_unsafe_supplements(library, ci, mi, verified):
    conflict = cleanup_offer(library, ci, mi, verified=verified, note="Written by Jo King.")
    assert conflict.summary_cleanup is None and not conflict.fill_source


def test_cover_list_reserves_room_for_new_but_not_existing_comicvine_ids():
    markers = ("[cv_vol_id:300]", "[cv_issue_id:301]")
    room = 4096 - len("\n\n" + TABLE + " " + " ".join(markers))
    exact = cleanup_offer("Done.", "Done." + TABLE, None, note="a" * room, markers=markers)
    assert exact.summary_cleanup is not None
    full = cleanup_offer("Done.", "Done." + TABLE, None, note="a" * (room + 1), markers=markers)
    assert full.summary_cleanup is None


def test_repeated_title_is_only_an_optional_move_to_notes():
    title = "The Forgotten"
    body = "Old legends-always.\n\nWho knows?"
    row = cleanup_offer(
        title + "\n\n" + body, "Old legends\u2014always. Who knows?", None, title=title
    )
    assert not row.fill_source and row.summary_cleanup
    assert row.summary_cleanup.summary == body
    assert row.summary_cleanup.notes == "My note.\n\n" + title


@pytest.mark.parametrize(
    ("library", "other", "verified"),
    [
        ("The Forgotten\n\nOld legends.", "Old tales.", True),
        ("The Forgotten\n\nOld legends.", "Old legends.", False),
        ("The Forgotten. Old legends.", "Old legends.", True),
        ("The forgotten\n\nOld legends.", "Old legends.", True),
        ("The Forgotten\n\nThe Forgotten\n\nOld legends.", "The Forgotten\n\nOld legends.", True),
    ],
)
def test_repeated_title_requires_exact_standalone_heading_and_body(library, other, verified):
    row = cleanup_offer(library, other, None, title="The Forgotten", verified=verified)
    assert row.summary_cleanup is None and not row.fill_source


def cleanup_offer(library, ci, mi, *, verified=True, note="My note.", markers=(), title=None):
    a = f"<ComicInfo><Summary>{ci}</Summary><Notes>{note} [cv_vol_id:300]</Notes></ComicInfo>"
    b = (
        "<MetronInfo><Series><Name>Example</Name></Series><Number>1</Number>"
        f"<Summary>{mi}</Summary></MetronInfo>"
        if mi
        else None
    )
    archive = reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, a.encode()),
            MetadataFile("MetronInfo.xml", 1 if b else 0, b.encode() if b else None),
        )
    )
    summary = IssueMetadataEditorField(
        key="issue.description",
        label="Summary",
        editable=True,
        current=library,
        proposed="",
        options=[
            IssueMetadataEditorOption(source=source, value=text, proof="proof")
            for source, text in (("ComicInfo.xml", ci), ("MetronInfo.xml", mi))
            if text
        ],
    )
    notes = IssueMetadataEditorField(
        key="issue.notes", label="Notes", editable=True, current=note, proposed=""
    )
    row = FileMetadataConflict(
        key="issue.description",
        label="Summary",
        options=[FileMetadataOption(source=o.source, value=o.value) for o in summary.options],
    )
    suggest_sync_choices(
        [row],
        [
            summary,
            notes,
            IssueMetadataEditorField(
                key="issue.title", label="Title", editable=True, current=title or "", proposed=""
            ),
        ],
        set(),
        archive=archive,
        verified_summary=verified,
        comicvine_markers=markers,
    )
    return row

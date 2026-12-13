"""Suggestions must never turn a protected, ambiguous or unsafe field into an edit."""

import pytest

from pullbox.schemas.issue_file_metadata import FileMetadataConflict, FileMetadataOption
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
)
from pullbox.services.issue_sync_choices import suggest_sync_choices


def suggest(key, left, right=None, *, current="", protected=False, verified=True):
    values = {"ComicInfo.xml": left}
    if right:
        values["MetronInfo.xml"] = right
    field = IssueMetadataEditorField(
        key="issue." + key,
        label=key.title(),
        current=current,
        proposed="",
        editable=True,
        options=[
            IssueMetadataEditorOption(source=s, value=v, proof="proof" if verified else None)
            for s, v in values.items()
        ],
    )
    row = FileMetadataConflict(
        key=field.key,
        label=key,
        options=[FileMetadataOption(source=s, value=v) for s, v in values.items()],
    )
    suggest_sync_choices([row], [field], {key} if protected else set())
    assert row.selected is None
    return row


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("description", "A summary"),
        ("cover_date", "2026-01-14"),
        ("page_count", "30"),
        ("credits", "Alex | writer"),
    ],
)
def test_only_proven_empty_unprotected_fields_are_suggested(key, value):
    assert suggest(key, value, value).fill_source == "ComicInfo.xml"
    assert suggest(key, value, protected=True).fill_source is None
    assert suggest(key, value, verified=False).fill_source is None
    assert suggest(key, value, current="Other").fill_source is None


@pytest.mark.parametrize(
    ("key", "left", "right"),
    [
        ("description", "First\n\nSecond", "First Second"),
        ("cover_date", "2026-01-01", "2026-01-14"),
        ("store_date", "2026-01", None),
        ("page_count", "30?", None),
        ("credits", "Alex | art director", None),
        ("credits", "Alex | art director", "Alex | writer"),
    ],
)
def test_do_not_guess_unrepresentable_or_different_values(key, left, right):
    row = suggest(key, left, right)
    assert not row.fill_source and not row.combined_value


def test_preserve_actionable_warning_on_a_genre_that_cannot_be_copied():
    row = FileMetadataConflict(
        key="xml.Genre", label="Genre", options=[], note="Enter the genres one per line."
    )
    field = IssueMetadataEditorField(
        key="issue.genres",
        xml_conflict_key=row.key,
        label="Genres",
        current="",
        proposed="",
        editable=True,
    )
    suggest_sync_choices([row], [field], set())
    assert row.note == "Enter the genres one per line."
    assert not row.fill_source and not row.combined_value

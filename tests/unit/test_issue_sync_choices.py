"""Suggestions must never turn a protected, ambiguous or unsafe field into an edit."""

import pytest
from defusedxml.ElementTree import fromstring
from pydantic import ValidationError

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChange,
    FileMetadataConflict,
    FileMetadataOption,
    FileMetadataReview,
)
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.issue_file_metadata import _only_verified_id_additions
from pullbox.services.issue_sync_choices import suggest_sync_choices
from pullbox.services.metadata_sync import change_review


def test_sync_warning_distinguishes_series_id_from_issue_ids_without_values():
    changes = [
        FileMetadataChange(document="MetronInfo.xml", field=path, before=None, after="private")
        for path in (
            "MetronInfo/Series[1]/@id",
            "MetronInfo/IDS[1]/ID[2]",
            "MetronInfo/IDS[1]/ID[2]/@source",
            "MetronInfo/PrivateTag[1]",
        )
    ]
    review = change_review(changes)
    assert review.fields == ("series.provider_id", "issue.provider_ids", "xml.metadata")
    assert "Series provider ID, Issue provider IDs" in review.reason
    assert "private" not in review.reason.casefold()


@pytest.mark.parametrize("linked_locg", [False, True])
def test_id_additions_require_intact_primary_and_exact_source_value_pairs(linked_locg):
    mi = fromstring(
        '<MetronInfo><IDS><ID source="Comic Vine" primary="true">10</ID></IDS></MetronInfo>'
    )
    verified = tuple(
        ExternalIdentityRef(ns, MetadataEntityKind.ISSUE, key)
        for ns, key in (
            (IdentityNamespace.COMICVINE, "10"),
            (IdentityNamespace.GCD, "20"),
            (IdentityNamespace.METRON, "30"),
        )
    )

    if linked_locg:
        verified += (ExternalIdentityRef(IdentityNamespace.LOCG, MetadataEntityKind.ISSUE, "40"),)

    def addition(index, value, source):
        path = f"MetronInfo/IDS[1]/ID[{index}]"
        return [
            FileMetadataChange(document="MetronInfo.xml", field=key, before=None, after=text)
            for key, text in [(path, value), (path + "/@source", source)]
        ]

    gcd = addition(2, "20", "Grand Comics Database")
    metron = addition(3, "30", "Metron")
    assert _only_verified_id_additions(mi, verified, gcd + metron)
    for invalid in (
        gcd + metron + addition(4, "40", "League of Comic Geeks"),
        gcd + metron[:1],
        gcd + addition(3, "20", "Metron"),
        gcd + addition(3, "30", "Grand Comics Database"),
        gcd + addition(1, "30", "Metron"),
        gcd + addition(3, "30", "Other"),
        [*gcd, metron[0].model_copy(update={"before": "31"}), metron[1]],
    ):
        assert not _only_verified_id_additions(mi, verified, invalid)
    mi.find("IDS/ID").attrib.pop("primary")
    assert not _only_verified_id_additions(mi, verified, gcd + metron)
    multiple = fromstring(
        '<MetronInfo><IDS><ID source="Comic Vine" primary="true">10</ID>'
        '<ID source="Grand Comics Database" primary="1">20</ID></IDS></MetronInfo>'
    )
    assert not _only_verified_id_additions(multiple, verified, metron)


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


def test_embedded_page_count_is_not_a_catalog_choice():
    with pytest.raises(ValidationError):
        FileMetadataReview.model_validate({"choices": {"issue.page_count": "ComicInfo.xml"}})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("description", "A summary"),
        ("cover_date", "2026-01-14"),
        ("credits", "Alex | writer"),
    ],
)
def test_only_proven_empty_unprotected_fields_are_suggested(key, value):
    assert suggest(key, value, value).fill_source == "ComicInfo.xml"
    assert suggest(key, value, protected=True).fill_source is None
    assert suggest(key, value, verified=False).fill_source is None
    assert suggest(key, value, current="Other").fill_source is None


@pytest.mark.parametrize(
    ("flat", "rich"),
    [
        ("GO!Next one.And now...Plus", "GO! Next one. And now... Plus"),
        ("A curse...but why?", "A curse...\n\nbut why?"),
        ("His power.THE NEXT", "His power.\n\nTHE NEXT"),
        ("D'Vana says she's here.", "D\u2019Vana says she\u2019s here."),
        ("She's here...Next!", "She\u2019s here\u2026\n\nNext!"),
        ("He's back!Now\u2014or never.", "He\u2019s back! Now \u2014 \u00a0or never."),
        ("The end... Or is it?", "The end\u2026 Or is it?"),
        ("No\u00a0space", "No space"),
    ],
)
def test_summary_spacing_or_apostrophes_copy_one_complete_document(flat, rich):
    assert suggest("description", flat, rich).fill_source == "MetronInfo.xml"
    assert suggest("description", rich, flat).fill_source == "ComicInfo.xml"
    for options in ({"protected": True}, {"verified": False}, {"current": "Different text"}):
        assert suggest("description", flat, rich, **options).fill_source is None


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("His power.THE NEXT", "His power? THE NEXT"),
        ("His power.THE NEXT", "His power.\n\nthe next"),
        ("His power. THE NEXT", "His power.\n\nTHE NEXT"),
        ("One.\n\nTwo.Three.", "One.Two.\n\nThree."),
        ("The re-print.", "The reprint."),
        ("Part 2.5", "Part 2. 5"),
        ("U.S.A.", "U. S. A."),
        ("example.com", "example. com"),
        ("Go!'Now'", "Go!\u2019Now\u2019"),
        ("END!Next.", "End! Next."),
        ("Hero!Next? Yes.", "Hero! Next. Yes."),
        ("The extra-length story...", "The extralength story\u2026"),
        ("One...Two.", "One... Two!"),
        ("One....Two.", "One.\u2026 Two."),
        ("First\n\nSecond", "First\nSecond"),
        ("One\u2014two.", "One-two."),
        ("GO!NEXT", "GO!\n\nnext"),
    ],
)
def test_summary_conflicts_do_not_guess_at_words_punctuation_or_layout(left, right):
    assert suggest("description", left, right).fill_source is None


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "different_text",
        "different_library",
        "locked_notes",
        "locked_summary",
        "notes_override",
        "notes_disagree",
        "unsafe_notes",
        "duplicate_note",
        "no_room_for_id",
        "missing_reference",
        "wrong_id",
        "wrong_url",
        "missing_proof",
    ],
)
@pytest.mark.parametrize("marker", ["Issue ID 301", "CVDB301"])
def test_summary_cleanup_only_offered_with_intact_references_and_safe_notes(case, marker):
    url = "https://comicvine.gamespot.com/example/4000-301/"
    extra = (
        "Tagged with ComicTagger 1.3.5 using info from Comic Vine on "
        "2024-01-21 00:41:34.  [Issue ID 301]"
    )
    left = "Last?" if case == "different_text" else "Last."
    right = f"Last.\n\n{extra.replace('Issue ID 301', marker)}\n\n{url}"
    note = {
        "notes_disagree": "My note.",
        "unsafe_notes": "Unknown cvid marker.",
        "duplicate_note": extra,
        "no_room_for_id": "x" * (4094 - len(extra)),
    }.get(case, "")
    ci = (
        f"<ComicInfo><Summary>{left}</Summary><Web>{url}</Web>"
        f"<Notes>{note} [cv_vol_id:300]</Notes></ComicInfo>"
    )
    link = url.replace("301", "302") if case == "wrong_url" else url
    mi = (
        '<MetronInfo><IDS><ID source="Metron" primary="true">42</ID></IDS>'
        '<Series id="12"><Name>Example</Name></Series>'
        f"<Number>50-X</Number><Summary>{right}</Summary>"
    )
    if case != "missing_reference":
        mi += f"<URLs><URL>{link}</URL></URLs>"
    mi += "</MetronInfo>"
    archive = reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, ci.encode()),
            MetadataFile("MetronInfo.xml", 1, mi.encode()),
        )
    )
    summary = IssueMetadataEditorField(
        key="issue.description",
        label="Summary",
        editable=True,
        proposed="",
        current="My version" if case == "different_library" else "",
        options=[
            IssueMetadataEditorOption(source="ComicInfo.xml", value=left, proof="proof"),
            IssueMetadataEditorOption(
                source="MetronInfo.xml",
                value=right,
                proof=None if case == "missing_proof" else "proof",
            ),
        ],
    )
    notes = IssueMetadataEditorField(
        key="issue.notes",
        label="Notes",
        editable=True,
        proposed="",
        current="Library note." if case == "notes_disagree" else "",
        overridden=case == "notes_override",
    )
    conflict = FileMetadataConflict(
        key="issue.description",
        label="Summary",
        options=[FileMetadataOption(source=o.source, value=o.value) for o in summary.options],
    )
    protected = {"locked_notes": {"notes"}, "locked_summary": {"description"}}.get(case, set())
    suggest_sync_choices(
        [conflict],
        [summary, notes],
        protected,
        archive=archive,
        comicvine_id=302 if case == "wrong_id" else 301,
    )
    assert bool(conflict.summary_cleanup) == (case == "valid")
    assert not conflict.fill_source and not conflict.selected


@pytest.mark.parametrize(
    ("key", "left", "right"),
    [
        ("description", "First\n\nSecond", "First Second"),
        ("cover_date", "2026-01-01", "2026-01-14"),
        ("store_date", "2026-01", None),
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

"""One vocabulary for both editors, preserving file-specific evidence."""

from xml.etree import ElementTree as ET

import pytest

from pullbox.services.archive_metadata_preservation import (
    ArchiveMetadataRenderError,
    apply_issue_labels,
)
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.issue_sync_choices import _combine
from pullbox.services.series_metadata_editor import _validated


@pytest.mark.parametrize("parse", [_validated, custom_issue_value])
def test_genres_standardize_known_aliases_only(parse):
    values = "super-hero\nSuperhero\nSci-Fi\nscience fiction\nNon-Fiction\nMy local genre"
    assert parse("genres", values) == (
        "Superhero",
        "Science Fiction",
        "Nonfiction",
        "My local genre",
    )
    assert parse(
        "genres", "horror\nhorror-suspense\nComedy\nhumor\nAction/Adventure\nAdventure"
    ) == ("Horror", "Horror-Suspense", "Comedy", "Humor", "Action/Adventure", "Adventure")
    assert parse("keywords", "Super-Hero\nSci-Fi") == ("Super-Hero", "Sci-Fi")


def test_only_genre_combine_uses_aliases():
    assert _combine("genres", ["Superhero", "Super-Hero"]) is None
    assert (
        _combine("genres", ["Sci-Fi\nMystery", "science fiction\nHorror"])
        == "Science Fiction\nMystery\nHorror"
    )
    assert _combine("tags", ["Sci-Fi", "Science Fiction"]) == "Sci-Fi\nScience Fiction"


def test_reviewed_genre_edit_retains_the_metron_id_on_canonical_label():
    ci = ET.fromstring("<ComicInfo/>")
    mi = ET.fromstring(
        '<MetronInfo><Genres><Genre id="10">Super-Hero</Genre></Genres></MetronInfo>'
    )
    apply_issue_labels(ci, mi, "Genre", "Genres/Genre", ("Mystery", "Superhero"))
    assert ci.findtext("Genre") == "Mystery, Superhero"
    assert [(n.text, n.get("id")) for n in mi.findall("Genres/Genre")] == [
        ("Mystery", None),
        ("Superhero", "10"),
    ]


def test_distinct_genre_ids_cannot_be_merged_by_spelling():
    ci = ET.fromstring("<ComicInfo/>")
    mi = ET.fromstring(
        '<MetronInfo><Genres><Genre id="10">Super-Hero</Genre>'
        '<Genre id="11">Superhero</Genre></Genres></MetronInfo>'
    )
    with pytest.raises(ArchiveMetadataRenderError, match="ambiguous"):
        apply_issue_labels(ci, mi, "Genre", "Genres/Genre", ("Superhero",))

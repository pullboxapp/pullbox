"""Round trips from the template builder must not manufacture import identities."""

from pathlib import Path

import pytest

from pullbox.core.collection_scanner import CollectionScanner
from pullbox.core.source_metadata import SourceMetadataExtractor


@pytest.mark.parametrize(
    "suffix", ["[Annual] [162083]", "[met-42] [cv-162083] [gcd-300] [locg-400]"]
)
def test_series_tokens_survive_folder_scan(suffix: str) -> None:
    assert CollectionScanner()._extract_folder_identity(f"Example (2024) {suffix}") == (
        "Example",
        2024,
        162083,
    )


@pytest.mark.parametrize(
    ("name", "number"),
    [
        ("John Carpenter's Tales of Science Fiction - Vortex 2.0 (2021) Vol 01 - Volume 2.cbz", 1),
        ("Marvel Action - Spider-Man - Spider-Chase (2019) TPB - Book 2.cbz", None),
        ("Marvel Action - Spider-Man - Spider-Chase (2019) TPB 01 - Book 2 [gcd-123].cbz", 1),
        ("Example (2024) 007 - Book 2.cbz", 7),
    ],
)
def test_book_subtitle_is_not_an_issue_number(name: str, number: int | None) -> None:
    source = SourceMetadataExtractor().from_release_title(
        name, source_path=str(Path("/comics") / name)
    )
    assert source.issue_number == number
    assert source.series_name and "[gcd" not in source.series_name


@pytest.mark.parametrize(
    "label", ["Deluxe", "Compendium", "One-Shot", "OGN", "HC", "Annual", "Special"]
)
def test_prefixed_and_legacy_ids_after_book_type(label: str) -> None:
    for tag in ("[135348]", "[cv-135348] [gcd-171766]"):
        assert CollectionScanner()._extract_folder_identity(f"Example (2021) [{label}] {tag}") == (
            "Example",
            2021,
            135348,
        )


def test_unknown_or_ambiguous_names_do_not_supply_a_trusted_cv_id() -> None:
    from pullbox.core.naming_identity import naming_ids

    for name in (
        "Box [123]",
        "Example (2024) [Unknown]",
        "Example (2024) [cv-0]",
        "Example (2024) [cv-999999999999999999]",
        "Example (2024) [cv-12] [cv-13]",
    ):
        assert CollectionScanner()._extract_folder_identity(name)[2] is None
    assert not naming_ids("Unsorted", "Example 101 (2024) [135348].cbz").file
    assert not naming_ids("Unsorted", "Example 101 [gcd-x] [met-0] [locg-1a].cbz").file


def test_shared_locg_parent_does_not_prove_an_edition() -> None:
    from pullbox.core.naming_identity import naming_ids
    from pullbox.services.naming_identity import NamingIndex

    ids = naming_ids("Annual (2024) [locg-100]", "Annual [locg-333].cbz")
    index = NamingIndex()
    index.add(ids.series[0], 1)
    index.parents[2] = "100"
    index.add(ids.file[0], 22)
    assert not index.series_owners(ids)
    assert not index.conflict(ids, 2, 22)
    assert index.conflict(ids, 1, 11)
    assert index.conflict(naming_ids("Annual (2024) [locg-333]"), 2, 22)


def test_repeated_series_ids_cannot_select_an_issue_with_the_same_digits() -> None:
    from pullbox.core.naming_identity import naming_ids
    from pullbox.services.naming_identity import NamingIndex

    ids = naming_ids("Harbor (2024) [met-21]", "Harbor [met-21] [met-101].cbz")
    index = NamingIndex()
    index.add(ids.series[0], 3)
    index.add(ids.file[0], 99)
    index.add(ids.file[1], 100)
    assert index.issue_tags(ids, 3) == (ids.file[1],)
    assert not index.conflict(ids, 3, 100)
    assert index.conflict(ids, 3, 99)
    assert not index.issue_tags(naming_ids("Harbor", "Harbor [met-21].cbz"), 3)

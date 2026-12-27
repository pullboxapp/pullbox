"""Identity evidence is independent of descriptive metadata and physical page counts."""

from dataclasses import replace

import pytest

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.models.issue import IssueType
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.download_identity import FileIdentityError, embedded_matches, filename_matches
from pullbox.services.search_targets import IssueSearchTarget

TARGET = IssueSearchTarget(
    11,
    7,
    "Canonical series",
    1,
    IssueType.ISSUE,
    series_year=2024,
    release_year=2024,
    alternate_names=["Other title"],
    series_issue_count=1,
    language="en",
    alternative_number="688",
    verified_alternative=True,
    isbn="9780306406157",
    upc="01234567890500111",
)


def xml(ci="", mi=""):
    return reconcile_archive_metadata(
        ArchiveMetadataFiles(
            MetadataFile("ComicInfo.xml", 1, f"<ComicInfo>{ci}</ComicInfo>".encode()),
            MetadataFile("MetronInfo.xml", 1, f"<MetronInfo>{mi}</MetronInfo>".encode()),
        )
    )


def test_edition_and_verified_alternative_must_be_corroborated():
    assert filename_matches(TARGET, "Other title 001 (2024).cbz")
    assert filename_matches(TARGET, "Canonical series #688 (2024).cbz")
    with pytest.raises(FileIdentityError):
        filename_matches(
            replace(TARGET, verified_alternative=False), "Canonical series #688 (2024).cbz"
        )
    with pytest.raises(FileIdentityError):
        filename_matches(TARGET, "Canonical series #688.cbz")
    with pytest.raises(FileIdentityError):
        filename_matches(replace(TARGET, multiple_series_runs=True), "Canonical series 001.cbz")
    assert filename_matches(
        replace(TARGET, issue_type=IssueType.HC), "Canonical series HC (2024).cbz"
    )
    with pytest.raises(FileIdentityError, match="Binding"):
        filename_matches(
            replace(TARGET, issue_type=IssueType.HC), "Canonical series TPB (2024).cbz"
        )


@pytest.mark.parametrize("number", ["-1", "0.5", "0", "50-X"])
def test_exact_issue_numbers_never_collapse(number):
    issue = replace(TARGET, issue_number_text=number)
    assert filename_matches(issue, f"Canonical series #{number} (2024).cbz")
    with pytest.raises(FileIdentityError):
        filename_matches(issue, "Canonical series #1 (2024).cbz")


@pytest.mark.parametrize(
    "ci,mi,reason",
    [
        ("<Number>1</Number><Number>2</Number>", "", "number"),
        ("<LanguageISO>fr</LanguageISO>", "", "language"),
        ("", "<Series><StartYear>2011</StartYear></Series>", "year"),
        ("<GTIN>9780140328721</GTIN>", "", "ISBN"),
        ("", "<GTIN><UPC>01234567890500211</UPC></GTIN>", "UPC"),
    ],
)
def test_even_verified_id_does_not_override_contradictions(ci, mi, reason):
    with pytest.raises(FileIdentityError, match=reason):
        embedded_matches(TARGET, xml(ci, mi), True)


def test_no_identity_from_descriptive_values_or_file_page_count():
    data = xml("<PageCount>16</PageCount><Title>Different</Title>", "<PageCount>450</PageCount>")
    assert not embedded_matches(TARGET, data, False)
    assert embedded_matches(TARGET, data, True)


def test_checksum_does_not_override_a_different_embedded_book_number():
    target = replace(
        TARGET,
        issue_type=IssueType.VOLUME,
        publication=TARGET.publication.model_copy(update={"volume_number": 2}),
    )
    with pytest.raises(FileIdentityError, match="book number"):
        embedded_matches(target, xml("<Format>Volume 3</Format>"), True, unchanged_managed=True)

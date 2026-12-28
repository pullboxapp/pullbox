"""Publication-aware rendering should not change catalog or file ownership."""

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.library_naming import (
    build_series_relative_path,
    compute_target_filename,
    validate_library_file_template,
    validate_series_path_template,
)
from pullbox.core.library_policy import load_library_ingest_policy
from pullbox.core.library_target_paths import predict_library_target_path
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.naming import format_comic_file
from pullbox.core.naming_fields import NamingMetadata
from pullbox.models.config import SystemConfig
from pullbox.models.issue import Issue, IssueType
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot, MatchConfidence
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publication import PublicationClassification
from pullbox.models.series import Series
from pullbox.schemas.publication import PublicationFacts
from pullbox.utilities.preview_builders import build_mass_rename_preview
from pullbox.utilities.schemas import MassRenamePreviewRequest


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Volume 1", "Book Vol 01.cbz"),
        ("Vol. 1 - Thaw", "Book Vol 01 - Thaw.cbz"),
        ("Volume 1: The Return", "Book Vol 01 - The Return.cbz"),
        ("Volume 2", "Book Vol 01 - Volume 2.cbz"),
        ("Volume 10", "Book Vol 01 - Volume 10.cbz"),
        ("Volume 1 of 2", "Book Vol 01 - Volume 1 of 2.cbz"),
    ],
)
def test_suppress_only_repeated_volume_prefixes(title: str, expected: str) -> None:
    assert (
        format_comic_file(
            "Book",
            title=title,
            issue_type="volume",
            volume=1,
            template="{Series} {Type} {Volume:02d} - {Title}",
        )
        == expected
    )
    assert format_comic_file(
        "Book", title=title, issue_type="volume", volume=1, template="{Title}"
    ).startswith(title.replace(":", " -"))


def test_token_scope_and_no_empty_directories() -> None:
    validate_series_path_template("{Publisher}/{Series} {SeriesIds} {MetronSeriesId:raw}")
    validate_library_file_template(
        "{SeriesIds} {IssueIds} {GcdIssueId} {ComicVineIssueId:raw} {LocgIssueId} "
        "{PublicationType:short} {EditionType} {Binding:long} {Construction} {IssueDesignation}"
    )
    for invalid in ("{IssueIds}", "{MetronIssueId}", "{SeriesIds:raw}", "{Binding:bogus}"):
        with pytest.raises(ValueError):
            validate_series_path_template(invalid)
    with pytest.raises(ValueError, match="unsafe segment"):
        build_series_relative_path(
            Series(title="Missing"), {"series_path_template": "{SeriesIds}/{Series}"}
        )


def test_tags_are_optional_and_never_partial_or_interpreted_twice() -> None:
    data = NamingMetadata(issue_ids={"locg": "44", "gcd": "3", "metron": "42"})
    assert (
        format_comic_file(
            "Winter {IssueIds}",
            metadata=data,
            template="{Series} - {ComicVineIssueId} {IssueIds}",
        )
        == "Winter {IssueIds} [gcd-3] [met-42] [locg-44].cbz"
    )
    with pytest.raises(ValueError, match="truncate"):
        format_comic_file("x" * 240, metadata=data, template="{Series} {IssueIds}")
    with pytest.raises(ValueError, match="truncate"):
        format_comic_file("x:" * 95, metadata=data, template="{Series} {IssueIds}")
    with pytest.raises(ValueError, match="unsafe"):
        format_comic_file("Winter", title="bad\x00title", template="{Title}", replace_illegal=False)
    with pytest.raises(ValueError):
        format_comic_file("Winter", template="{IssueIds}")
    with pytest.raises(ValueError):
        format_comic_file("Winter", title="../a", template="{Title}", replace_illegal=False)


@pytest.mark.parametrize(
    ("designation", "expected"), [("annual", "annual"), ("special", "special"), (None, "one_shot")]
)
def test_designation_takes_precedence_over_one_shot(designation: str | None, expected: str) -> None:
    facts = PublicationFacts(issue_designation=designation, publishing_format="one_shot")
    assert NamingMetadata(facts=facts).naming_type("issue") == expected


def test_no_duplicate_long_or_short_binding_or_missing_volume() -> None:
    data = NamingMetadata(facts=PublicationFacts(binding="hardcover"))
    assert (
        format_comic_file(
            "Winter",
            issue_type="hc",
            title="HC",
            metadata=data,
            template="{Series} {Type:long} - {Title} {IssueIds}",
        )
        == "Winter Hardcover.cbz"
    )
    assert (
        format_comic_file(
            "Winter",
            issue_type="gn",
            title="Graphic Novel",
            metadata=data,
            template="{Series} {Type:short} {Binding:short} - {Title}",
        )
        == "Winter GN HC.cbz"
    )
    assert (
        format_comic_file(
            "Winter",
            issue_type="gn",
            title="Graphic",
            metadata=data,
            template="{Series} {Type:long} - {Title}",
        )
        == "Winter Graphic Novel - Graphic.cbz"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Winter (2024) Deluxe Edition 1", "Winter Deluxe 01.cbz"),
        ("Winter (2024) Deluxe Edition", "Winter Deluxe.cbz"),
        ("Winter (2024) Deluxe Edition 2024", "Winter Deluxe.cbz"),
        ("Winter (2024) Deluxe Edition 2", "Winter Deluxe.cbz"),
    ],
)
def test_numbered_editions_need_real_evidence(source: str, expected: str) -> None:
    series = Series(title="Winter", sort_title="Winter")
    issue = Issue(issue_number=1, issue_type=IssueType.DELUXE)
    assert (
        compute_target_filename(
            issue,
            series,
            Path(source + ".cbz"),
            {"non_standard_file_template": "{Series} {Type} {Volume:02d} - {Title}"},
            metadata=NamingMetadata(collection_count=1),
        )
        == expected
    )


@pytest.mark.asyncio
async def test_placement_and_mass_rename_use_same_verified_metadata(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    session = db_session
    root = LibraryRoot(name="Library", path=str(tmp_path), enabled=True)
    series = Series(
        title="Winter",
        sort_title="Winter",
        year_start=2024,
        language="en-US",
        country="United States",
        library_root=root,
    )
    issue = Issue(
        series=series,
        issue_type=IssueType.ISSUE,
        issue_number=1,
        title="HC",
        store_date=date(2025, 1, 3),
        alternative_number="007",
    )
    session.add_all([root, series, issue])
    await session.flush()
    verified = IdentityVerificationState.VERIFIED
    for provider, number in (("metron", "30"), ("comicvine", "10"), ("gcd", "20"), ("locg", "40")):
        ns = IdentityNamespace(provider)
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=ns,
                external_id=number,
                verification_state=verified,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        link = IssueExternalIdentity(
            issue_id=issue.id,
            identity_namespace=ns,
            external_id=number + "1",
            verification_state=IdentityVerificationState.STALE if provider == "gcd" else verified,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        session.add(link)
        await session.flush()
        if provider == "locg":
            session.add(
                PublicationClassification(
                    issue_identity_id=link.id,
                    source="locg",
                    external_id=link.external_id,
                    identity_revision=link.revision,
                    edition_types=["omnibus"],
                    raw_labels={"label": "Omnibus", "binding": "Hardcover"},
                )
            )
    for key, value in {
        "series_folder_template": "{Series} {Language} {Country} {SeriesIds}",
        "non_standard_file_template": (
            "{Series} {EditionType} {Binding:short} {Volume:02d} - {Title} "
            "{AlternativeIssueNumber} {StoreDate} {IssueIds} {GcdIssueId} {MetronIssueId:raw}"
        ),
    }.items():
        await session.merge(SystemConfig(key=key, value=value))
    await session.flush()
    source = tmp_path / "source.cbz"
    policy = await load_library_ingest_policy(session)
    target = await predict_library_target_path(session, source, issue, series, root, policy, True)
    assert target.parent.name == "Winter en US [cv-10] [gcd-20] [met-30] [locg-40]"
    assert target.name == "Winter Omnibus HC 007 2025-01-03 [cv-101] [met-301] [locg-401] 301.cbz"
    source.write_bytes(b"unchanged")
    session.add(
        LibraryFile(
            issue=issue,
            library_root=root,
            file_path=str(source),
            file_name=source.name,
            file_format=FileFormat.CBZ,
            file_size=9,
            file_modified_at=datetime.now(UTC),
            match_confidence=MatchConfidence.HIGH,
        )
    )
    await session.flush()
    preview = await build_mass_rename_preview(
        MassRenamePreviewRequest(target="files", scope="library"), session=session
    )
    assert preview.items[0].template_key == "non_standard_file_template"
    assert preview.items[0].proposed_name == target.name
    assert issue.title == "HC" and issue.issue_type == IssueType.ISSUE
    assert source.read_bytes() == b"unchanged" and not target.exists()
    await session.merge(SystemConfig(key="non_standard_file_template", value="{GcdIssueId}"))
    await session.flush()
    blocked = await build_mass_rename_preview(
        MassRenamePreviewRequest(target="files", scope="library"), session=session
    )
    assert blocked.items[0].status == "blocked"
    assert not blocked.items[0].actionable
    assert source.read_bytes() == b"unchanged"


@pytest.mark.parametrize(
    ("binding", "kind", "title", "template", "expected"),
    [
        ("trade_paperback", "tpb", "TPB/HC", "{Type}", "TPB"),
        ("hardcover", "hc", "HC/TPB", "{Type:long}", "Hardcover"),
        ("hardcover", "hc", "tpb / hc", "{Binding:short}", "HC"),
        ("hardcover", "hc", "Trade Paperback / Hardcover", "{Binding}", "Hardcover"),
        ("hardcover", "hc", "HC/TPB: Origins", "{Type}", "HC - HC - TPB - Origins"),
        ("hardcover", "hc", "HC/TPB", "", "HC - TPB"),
        ("softcover", "gn", "HC/TPB", "{Type}", "GN - HC - TPB"),
        (None, "gn", "TPB/HC", "{Type}", "GN - TPB - HC"),
    ],
)
def test_compound_title_requires_a_rendered_matching_format(
    binding: str | None, kind: str, title: str, template: str, expected: str
) -> None:
    assert (
        format_comic_file(
            "Example",
            title=title,
            issue_type=kind,
            metadata=NamingMetadata(facts=PublicationFacts(binding=binding)),
            template="{Series} " + template + " - {Title}" if template else "{Series} {Title}",
        )
        == f"Example {expected}.cbz"
    )

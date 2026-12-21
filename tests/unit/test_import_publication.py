"""Publication evidence never substitutes for a provider identity or an owned edition."""

import json
import zipfile
from dataclasses import replace

import pytest
from sqlalchemy import select

from pullbox.core.collection_scanner import CollectionScanner
from pullbox.core.source_metadata import MetadataSignal, SourceMetadataExtractor
from pullbox.core.type_semantics import canonical_issue_type_for_series_type
from pullbox.models.import_job import ImportedFile, ImportedSeries, ImportJob, ImportSourceType
from pullbox.models.issue import IssueType
from pullbox.models.series import SeriesType
from pullbox.services.import_duplicates import duplicate_target_state
from pullbox.services.import_file_match_candidates import FileMatchCandidate
from pullbox.services.import_file_match_outcomes import apply_matched_file_outcome
from pullbox.services.import_scan_helpers import validate_discovered_files_safety
from pullbox.services.import_scan_materialization import materialize_discovered_scan_results
from pullbox.services.import_source_metadata import load_deferred_source_metadata_for_import_file


@pytest.mark.parametrize("kind", list(SeriesType))
def test_every_written_sidecar_type_round_trips(tmp_path, kind):
    value = "Print" if kind == SeriesType.STANDARD else kind.value
    (tmp_path / "series.json").write_text(json.dumps({"booktype": value}))
    assert SourceMetadataExtractor().read_sidecars(tmp_path)[
        "booktype"
    ] == canonical_issue_type_for_series_type(kind)


@pytest.mark.parametrize(
    "label, expected, binding, edition",
    [
        ("OGN HC", "ogn", "hardcover", "original_graphic_novel"),
        ("Hardcover Omnibus", "omnibus", "hardcover", "omnibus"),
        ("Deluxe Edition HC", "deluxe", "hardcover", "deluxe"),
        ("GN TPB", "gn", "trade_paperback", None),
        ("Graphic.Novel HC", "gn", "hardcover", None),
        ("One-Shot HC", "one_shot", "hardcover", None),
        ("Trade Paperback", "tpb", "trade_paperback", None),
    ],
)
def test_compound_labels_are_consistent_across_import_sources(
    tmp_path, label, expected, binding, edition
):
    folder = tmp_path / f"Sample {label} (2024)"
    folder.mkdir()
    (folder / "series.json").write_text(json.dumps({"booktype": label}))
    reader = SourceMetadataExtractor()
    row = reader.from_path(folder / f"Sample {label} (2024).cbz", include_archive_comicinfo=False)
    assert row.issue_type.value == expected
    assert row.folder_issue_type == row.issue_type == reader.read_sidecars(folder)["booktype"]
    sources = row.diagnostics["publication_evidence"]
    for source in ["filename", "folder", "series.json"]:
        if expected == "gn":
            assert sources[source]["publishing_format"] == "graphic_novel"
        assert sources[source]["binding"] == binding
        if edition:
            assert edition in sources[source]["edition_types"]


@pytest.mark.parametrize(
    "booktype,name,expected",
    [
        ("hardcover", "Persephone OGN", "ogn"),
        ("volume", "Batman Deluxe 01", "deluxe"),
        ("volume", "Joker TPB 01", "tpb"),
        ("Print", "Example One-Shot", "one_shot"),
        ("unknown label", "Example Omnibus", "omnibus"),
        ("TPB", "Example 001", "tpb"),
    ],
)
def test_series_default_does_not_erase_specific_file_designation(
    tmp_path, booktype, name, expected
):
    (tmp_path / "series.json").write_text(json.dumps({"booktype": booktype}))
    row = SourceMetadataExtractor().from_path(
        tmp_path / f"{name}.cbz", include_archive_comicinfo=False
    )
    assert row.issue_type.value == expected
    if booktype == "hardcover":
        assert row.signals["issue_type"] == MetadataSignal.RELEASE_TITLE
        assert row.diagnostics["publication_evidence"]["series.json"]["binding"] == "hardcover"


@pytest.mark.parametrize(
    "name,ordinal,number",
    [
        ("Not Drunk Enough (2017) Vol 02 - Book Two", "volume", 2),
        ("Tour of Duty - Book One", "book", 1),
        ("Alien Vol. 003 HC", "volume", 3),
    ],
)
def test_book_numbers_are_not_series_years(tmp_path, name, ordinal, number):
    row = SourceMetadataExtractor().from_path(
        tmp_path / f"{name}.cbz", include_archive_comicinfo=False
    )
    evidence = row.diagnostics["publication_evidence"]["filename"]
    assert evidence["volume_designation"] == ordinal
    assert evidence["volume_number"] == number


def test_no_false_binding_or_ordinal_from_ordinary_issue(tmp_path):
    reader = SourceMetadataExtractor()
    for name in ["Sample v2024 #2", "Example Issue 2 - Special Selection", "Example #5"]:
        row = reader.from_path(tmp_path / f"{name}.cbz", include_archive_comicinfo=False)
        assert row.issue_type == IssueType.ISSUE
        assert not row.diagnostics.get("publication_evidence", {}).get("filename")


async def test_staged_file_keeps_conflicting_xml_sources_without_rereading(tmp_path, db_session):
    folder = tmp_path / "Harbor (2019) [Omnibus]"
    folder.mkdir()
    (folder / "series.json").write_text(
        json.dumps({"booktype": "omnibus", "binding": "Hardcover with dustjacket"})
    )
    (folder / "cvinfo").write_text("BookType: TPB")
    p = folder / "Harbor Omnibus HC (2019).cbz"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("1.jpg", b"page one")
        z.writestr("2.jpg", b"page two")
        z.writestr(
            "ComicInfo.xml",
            b"<ComicInfo><Series>Harbor</Series><Number>1</Number>"
            b"<Format>Trade Paperback</Format></ComicInfo>",
        )
        z.writestr(
            "MetronInfo.xml",
            b"<MetronInfo><Series><Name>Harbor</Name><Format>Hardcover</Format></Series><Number>1</Number></MetronInfo>",
        )
    before = p.read_bytes()
    groups = await CollectionScanner().scan_files([str(p)], root_path=tmp_path)
    await validate_discovered_files_safety(db_session, groups)
    job = ImportJob(source_path=str(tmp_path), source_type=ImportSourceType.FILESYSTEM)
    db_session.add(job)
    await db_session.flush()
    await materialize_discovered_scan_results(db_session, job, groups)
    f = await db_session.scalar(select(ImportedFile))
    series = await db_session.scalar(select(ImportedSeries))
    data = f.diagnostics["source_metadata"]
    facts = data["publication_evidence"]
    assert facts["series.json"]["binding"] == "hardcover"
    assert facts["cvinfo"]["binding"] == "trade_paperback"
    assert facts["folder"]["edition_types"] == ["omnibus"]
    assert facts["filename"]["binding"] == "hardcover"
    assert facts["ComicInfo.xml"]["binding"] == "trade_paperback"
    assert facts["MetronInfo.xml"]["binding"] == "hardcover"
    assert f.diagnostics["source_issue_type"] == "omnibus"
    assert p.read_bytes() == before
    from pullbox.services.import_review_recheck import inspect_review_source

    fresh, content, _ = inspect_review_source(
        p,
        SourceMetadataExtractor().from_path(p),
        {},
        roots=[(tmp_path, tmp_path.resolve())],
        block_dangerous=True,
        max_archive_size=1000000,
        accept_replaced_files=True,
        sidecars={},
    )
    assert not content.get("file_safety")
    assert fresh.diagnostics["publication_evidence"] == facts
    f.diagnostics = {
        **f.diagnostics,
        "source_metadata": {**data, "archive_metadata_deferred": True},
    }
    p.rename(p.with_suffix(".removed"))
    recovered = await load_deferred_source_metadata_for_import_file(series, f)
    assert recovered.diagnostics["publication_evidence"] == facts


def test_provider_facts_are_target_scoped_not_a_copy_of_the_import_type():
    f = ImportedFile(
        file_name="Harbor TPB.cbz",
        parsed_issue_number=1.0,
        diagnostics={"source_issue_type": "tpb"},
    )
    series = ImportedSeries(raw_series_name="Harbor", cv_title="Harbor Omnibus", cv_id=12)
    target = FileMatchCandidate(None, 123, 1.0, False, None, "HC", "high", "comicvine_id")

    def accept(candidate):
        apply_matched_file_outcome(
            f,
            series,
            candidate,
            duplicate_series=False,
            duplicate_target_state=duplicate_target_state,
        )

    accept(target)
    facts = f.diagnostics["target_publication_evidence"]
    assert facts["comicvine_series"]["edition_types"] == ["omnibus"]
    assert facts["comicvine_issue"]["binding"] == "hardcover"
    assert f.diagnostics["source_issue_type"] == "tpb"
    series.cv_title = "Harbor"
    accept(replace(target, matched_issue_cv_id=456, target_issue_title="The Paperback Writer"))
    assert not f.diagnostics.get("target_publication_evidence")


async def test_selected_layout_understands_a_bare_volume_label(tmp_path):
    from pullbox.core.library_layout import ImportLayoutMode, SourceLayoutSpec

    folder = tmp_path / "volume" / "Example"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / "Example 001.cbz", "w") as archive:
        archive.writestr("1.jpg", b"one")
    scanner = CollectionScanner(
        source_layout=SourceLayoutSpec(
            mode=ImportLayoutMode.CUSTOM,
            series_path_template="{Type}/{Series}",
            fallback_to_auto=False,
        )
    )
    (group,) = [x async for x in scanner.scan(tmp_path)]
    assert group.files[0].issue_type == IssueType.VOLUME
    evidence = group.files[0].metadata_diagnostics["publication_evidence"]
    assert evidence["source_layout"]["volume_designation"] == "volume"


def test_mixed_binding_and_volume_year_are_not_claims(tmp_path):
    reader = SourceMetadataExtractor()
    data = reader.from_path(tmp_path / "Example TPB HC (2024).cbz", include_archive_comicinfo=False)
    assert not data.diagnostics["publication_evidence"]["filename"].get("binding")
    assert set(data.diagnostics["publication_evidence"]["filename"]["binding_options"]) == {
        "hardcover",
        "trade_paperback",
    }
    data = reader.from_path(tmp_path / "Example Vol. 2024 #1.cbz", include_archive_comicinfo=False)
    assert (
        not data.diagnostics.get("publication_evidence", {})
        .get("filename", {})
        .get("volume_number")
    )


def test_validated_snapshot_keeps_its_own_binding_and_cannot_claim_identity(tmp_path):
    from datetime import UTC, datetime

    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.core.series_sidecar import render_series_sidecar
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues

    snapshot = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES,
        identities=(),
        values=MetadataValues(series_type="omnibus", binding="Hardcover with dustjacket"),
        origins=(),
    )
    payload = render_series_sidecar(snapshot, (), None, updated_at=datetime.now(UTC))
    sidecar = tmp_path / "series.json"
    sidecar.write_bytes(payload)
    reader = SourceMetadataExtractor()
    seen = reader.read_sidecars(tmp_path)
    assert seen["publication_evidence"]["series.json"]["edition_types"] == ["omnibus"]
    assert seen["publication_evidence"]["series.json:pullbox"]["binding"] == "hardcover"
    assert seen["series_sidecar"]["identities"] == []
    bad = json.loads(payload)
    bad["pullbox"]["schema_version"] = 99
    sidecar.write_text(json.dumps(bad))
    seen = reader.read_sidecars(tmp_path)
    assert "series.json:pullbox" not in seen["publication_evidence"]
    assert seen["series_sidecar"]["problems"] == ["invalid_series_sidecar"]

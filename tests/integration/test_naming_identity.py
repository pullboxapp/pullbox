"""Only independently verified local identities may corroborate naming hints."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries
from pullbox.schemas.import_job import ImportJobCreate
from pullbox.services.db_check_service import build_referential_findings
from pullbox.services.manual_import_identity import (
    ManualIssueIdentityConflictError,
    check_manual_import_identity,
)
from tests.integration.test_metron_folder_import import _archive, _service, _setup


@pytest.mark.parametrize("tag", ["[met-102]", "[met-101] [met-102]"])
async def test_manual_import_does_not_override_tag_disagreements(
    db_session, tmp_path: Path, tag: str
):
    _, _, issue = await _setup(db_session, tmp_path)
    path = tmp_path / "Harbor Lights (2024) [met-21]" / f"Harbor Lights 003 {tag}.cbz"
    _archive(path)
    with pytest.raises(ManualIssueIdentityConflictError):
        await check_manual_import_identity(db_session, issue, path)


@pytest.mark.parametrize("conflict", [False, True])
async def test_scanned_issue_tags_are_not_xml_evidence(db_session, tmp_path: Path, conflict: bool):
    root, series, issue = await _setup(db_session, tmp_path)
    source = tmp_path / "source"
    folder = source / "Harbor Lights (2024) [met-21]"
    folder.mkdir(parents=True)
    tag = "102" if conflict else "101"
    path = folder / f"Harbor Lights 003 (2024) [met-21] [met-{tag}].cbz"
    with ZipFile(path, "w") as archive:
        archive.writestr("1.jpg", b"one")
        archive.writestr("2.jpg", b"two")
    service = _service()
    job = await service.create_job(
        db_session,
        ImportJobCreate(
            source_path=str(source),
            source_type="filesystem",
            target_library_root_id=root.id,
        ),
    )
    await service.start_scan(db_session, job.id)
    group = (await db_session.scalars(select(ImportedSeries))).one()
    file = (await db_session.scalars(select(ImportedFile))).one()
    assert group.series_id == series.id
    assert group.cv_match_method == "verified_folder_ids"
    assert not file.comicvine_issue_id
    assert not file.diagnostics["source_metadata"]["metron_import"]["identities"]
    if conflict:
        assert file.matched_issue_id is None
        assert file.diagnostics["conflict_type"] == "naming_identity_conflict"
    else:
        assert file.status == ImportedFileStatus.MATCHED
        assert file.matched_issue_id == issue.id
        assert await check_manual_import_identity(db_session, issue, path)


async def test_folder_recovery_requires_unique_consistent_ids(db_session, tmp_path: Path):
    root, series, _ = await _setup(db_session, tmp_path)
    series.library_root_id = root.id
    series.path = str(Path(root.path) / "Missing")
    series.comicvine_id = 54
    await db_session.flush()
    folder = Path(root.path) / "Harbor Lights (2024) [met-21]"
    folder.mkdir()
    findings = await build_referential_findings(db_session)
    assert any(f["file_path"] == str(folder) for f in findings)
    duplicate = Path(root.path) / "Another (2024) [met-21]"
    duplicate.mkdir()
    assert not await build_referential_findings(db_session)
    duplicate.rmdir()
    folder.rename(Path(root.path) / "Harbor Lights (2024) [met-22] [cv-54]")
    assert not await build_referential_findings(db_session)


async def test_locg_parent_needs_independent_title_and_year_for_recovery(
    db_session, tmp_path: Path
):
    from pullbox.core.metadata_identity import IdentityNamespace

    root, series, _ = await _setup(db_session, tmp_path, namespace=IdentityNamespace.LOCG)
    series.library_root_id = root.id
    series.path = str(Path(root.path) / "Missing")
    await db_session.flush()
    folder = Path(root.path) / "Harbor Lights (2024) [locg-21]"
    folder.mkdir()
    assert any(f["file_path"] == str(folder) for f in await build_referential_findings(db_session))
    folder.rename(Path(root.path) / "Harbor Lights Annual (2024) [locg-21]")
    assert not await build_referential_findings(db_session)


@pytest.mark.parametrize("tag,agrees", [("101", True), ("111", False)])
def test_deferred_import_recovery_checks_tags_without_treating_them_as_xml(tag, agrees):
    from pullbox.services.import_recovery_identity import (
        catalog_file_identity,
        catalog_target_agrees,
    )

    name = f"Harbor Lights 003 (2024) [cv-{tag}].cbz"
    file = ImportedFile(file_path=f"/books/Harbor Lights (2024) [cv-21]/{name}", file_name=name)
    hints = catalog_file_identity(file)
    assert hints and hints["evidence"] == "filename_parse"
    assert hints["issue_cv_id"] is None
    assert (
        catalog_target_agrees(
            hints,
            {
                "title": "Harbor Lights",
                "cv_id": 21,
                "summary": {"provider_id": "101", "issue_number": 3, "release_date": "2024-08-01"},
            },
        )
        is agrees
    )

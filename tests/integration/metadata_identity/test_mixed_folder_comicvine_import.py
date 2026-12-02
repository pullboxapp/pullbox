"""Only independently proven ComicVine files may leave mixed-folder review."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.import_job import ImportedFile, ImportedFileStatus
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.schemas.import_job import ConfirmImportRequest, ImportJobCreate
from tests.integration.test_metron_folder_import import _archive, _service, _setup


@pytest.fixture
async def db_session(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        yield session


def _comic(path, series=500, issue=604, number="4a", *, untagged=False, conflict=False):
    xml = (
        f"<ComicInfo><Series>Other Harbor</Series><Number>{number}</Number>"
        f"<Notes>[cv_vol_id:{series}] [cv_issue_id:{issue}]</Notes>"
        f"<Web>https://comicvine.gamespot.com/issue/4000-{issue}/</Web></ComicInfo>"
    )
    if conflict:
        return _archive(
            path, primary="Comic Vine", series_id="500", issue_id="605", number=number, extra=xml
        )
    with ZipFile(path, "w") as archive:
        archive.writestr("page001.jpg", b"page one")
        archive.writestr("page002.jpg", b"page two")
        if not untagged:
            archive.writestr("ComicInfo.xml", xml)
    return path.read_bytes()


@pytest.mark.parametrize("changed", [False, True], ids=["rollback", "changed-before-placement"])
async def test_mixed_folder_requires_local_issue_and_parent_before_placement(
    db_session, tmp_path, changed
):
    root, native_series, native_issue = await _setup(db_session, tmp_path, number="4a")
    native_series.comicvine_id = 300
    native_issue.comicvine_id = 603
    series = Series(
        title="Other Harbor", sort_title="Other Harbor", year_start=2024, comicvine_id=500
    )
    db_session.add(series)
    await db_session.flush()
    known = Issue(series_id=series.id, comicvine_id=604, issue_number=4, issue_number_text="4a")
    db_session.add(known)
    await db_session.commit()

    source = tmp_path / "source"
    folder = source / "Other Harbor (2024) [cv-500]"
    native = folder / "Harbor Lights 004a.cbz"
    exact = folder / "Other Harbor 004a.cbz"
    originals = {native: _archive(native, number="4a"), exact: _comic(exact)}
    for name, kwargs in (
        ("untagged", {"untagged": True}),
        ("wrong parent", {"issue": 603}),
        ("unknown issue", {"issue": 999}),
        ("wrong suffix", {"number": "4b"}),
        ("contradictory XML", {"conflict": True}),
    ):
        path = folder / f"Other Harbor 004a ({name}).cbz"
        originals[path] = _comic(path, **kwargs)
    service = _service()
    job = await service.create_job(
        db_session,
        ImportJobCreate(
            source_path=str(source), source_type="filesystem", target_library_root_id=root.id
        ),
    )
    await service.start_scan(db_session, job.id)
    files = {Path(f.file_path): f for f in (await db_session.scalars(select(ImportedFile))).all()}
    assert files[native].matched_issue_id == native_issue.id
    assert not any(file.include_in_import for file in files.values())
    for path in originals.keys() - {native, exact}:
        assert files[path].matched_issue_id is None
        assert files[path].status == ImportedFileStatus.NO_MATCH
    file = files[exact]
    assert file.matched_issue_id == known.id
    assert file.status == ImportedFileStatus.MATCHED
    await service.update_file_selection(db_session, job.id, file.id, include_in_import=True)
    await service.confirm_import(
        db_session, job.id, ConfirmImportRequest(series_ids=[file.import_series_id])
    )
    await db_session.commit()
    if changed:
        async with AsyncSession(db_session.bind) as other:
            await other.execute(
                update(Series).where(Series.id == series.id).values(comicvine_id=501)
            )
            await other.commit()
    await service.run_import(db_session, job.id)
    placed = (await db_session.scalars(select(LibraryFile))).all()
    if changed:
        assert not placed
        assert "no longer agrees" in (file.error_message or "")
    else:
        assert [item.issue_id for item in placed] == [known.id]
        destination = Path(placed[0].file_path)
        assert destination.is_file()
        assert await service.rollback_import(db_session, job.id)
        assert not destination.exists()
        assert await db_session.scalar(select(LibraryFile.id)) is None
    assert all(p.read_bytes() == contents for p, contents in originals.items())
    for method in ("get_series", "get_issues_for_series", "search_series"):
        getattr(service._metadata_service._provider, method).assert_not_awaited()

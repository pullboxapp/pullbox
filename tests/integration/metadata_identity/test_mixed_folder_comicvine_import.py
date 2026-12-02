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
    volume_note = f"[cv_vol_id:{series}] " if series is not None else ""
    xml = (
        f"<ComicInfo><Series>Other Harbor</Series><Number>{number}</Number>"
        f"<Notes>{volume_note}[cv_issue_id:{issue}]</Notes>"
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


@pytest.mark.parametrize("case", ["parent", "suffix", "suffix-issue-id-only"])
async def test_ordinary_match_holds_embedded_local_disagreement(db_session, tmp_path, case):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from pullbox.services.import_review_source_actions import (
        process_source_action,
        queue_source_action,
    )

    root, native_series, native_issue = await _setup(db_session, tmp_path)
    native_series.comicvine_id = 300
    series = Series(
        title="Other Harbor", sort_title="Other Harbor", year_start=2024, comicvine_id=500
    )
    db_session.add(series)
    await db_session.flush()
    target = Issue(series_id=series.id, comicvine_id=604, issue_number=4, issue_number_text="4a")
    db_session.add(target)
    await db_session.commit()

    source = tmp_path / "source"
    folder = source / ("Other Harbor (2024) [cv-500]" if case == "parent" else "Mixed")
    native = folder / "Harbor Lights 003.cbz"
    originals = {native: _archive(native)}
    comic = folder / "Other Harbor 004a.cbz"
    if case == "parent":
        originals[comic] = _comic(comic)
        disputed = folder / "Other Harbor 004a (wrong parent).cbz"
        originals[disputed] = _comic(disputed, series=300)
        for label, opts in (
            ("untagged", {"untagged": True}),
            ("unknown issue", {"issue": 999}),
            ("wrong suffix", {"number": "4b"}),
            ("contradictory XML", {"conflict": True}),
        ):
            path = folder / f"Other Harbor 004a ({label}).cbz"
            originals[path] = _comic(path, **opts)
    else:
        disputed = comic
        originals[disputed] = _comic(
            disputed, series=None if case.endswith("only") else 500, number="4b"
        )
        sibling = folder / "Other Harbor 006.cbz"
        originals[sibling] = _comic(sibling, issue=606, number="6")
    service = _service()
    job = await service.create_job(
        db_session,
        ImportJobCreate(
            source_path=str(source), source_type="filesystem", target_library_root_id=root.id
        ),
    )
    await service.start_scan(db_session, job.id)
    files = {Path(f.file_path): f for f in (await db_session.scalars(select(ImportedFile))).all()}
    held = files[disputed]
    assert held.status == ImportedFileStatus.NO_MATCH
    assert held.matched_issue_id is None and held.matched_issue_cv_id is None
    assert not held.include_in_import
    message = held.diagnostics["rejection_reason"]
    if case == "parent":
        assert "300" in message and "500" in message
        assert (
            files[comic].status == ImportedFileStatus.MATCHED
            and files[comic].matched_issue_id == target.id
        )
    else:
        assert "#4B" in message and "#4A" in message
    assert files[native].matched_issue_id == native_issue.id

    async def recheck():
        await queue_source_action(db_session, job.id, held.id)
        await db_session.commit()
        parent = await process_source_action(
            async_sessionmaker(db_session.bind, expire_on_commit=False), job.id, held.id
        )
        assert parent == held.import_series_id
        await db_session.refresh(held)
        await service.rematch_imported_series_files(db_session, job.id, parent)

    await recheck()
    assert held.status == ImportedFileStatus.NO_MATCH and held.matched_issue_id is None
    assert all(path.read_bytes() == data for path, data in originals.items())
    if case != "parent":
        corrected = _comic(disputed)
        await recheck()
        assert held.status == ImportedFileStatus.MATCHED and held.matched_issue_id == target.id
        assert not held.include_in_import and disputed.read_bytes() == corrected
    assert await db_session.scalar(select(LibraryFile.id)) is None


async def test_ordinary_comicvine_number_changed_after_confirm(db_session, tmp_path):
    root, series, target = await _setup(db_session, tmp_path, number="4a")
    series.comicvine_id, target.comicvine_id = 500, 604
    await db_session.commit()
    source = tmp_path / "source"
    path = source / "Harbor Lights (2024) [cv-500]" / "Harbor Lights 004a.cbz"
    original = _archive(
        path,
        primary="Comic Vine",
        series_id="500",
        issue_id="604",
        number="4a",
        extra=(
            "<ComicInfo><Series>Harbor Lights</Series><Number>4a</Number>"
            "<Notes>[cv_vol_id:500] [cv_issue_id:604]</Notes></ComicInfo>"
        ),
    )
    service = _service()
    job = await service.create_job(
        db_session,
        ImportJobCreate(
            source_path=str(source), source_type="filesystem", target_library_root_id=root.id
        ),
    )
    await service.start_scan(db_session, job.id)
    file = (await db_session.scalars(select(ImportedFile))).one()
    assert file.status == ImportedFileStatus.MATCHED and file.matched_issue_id == target.id
    await service.update_file_selection(db_session, job.id, file.id, include_in_import=True)
    await service.confirm_import(
        db_session, job.id, ConfirmImportRequest(series_ids=[file.import_series_id])
    )
    await db_session.commit()
    async with AsyncSession(db_session.bind) as other:
        await other.execute(
            update(Issue).where(Issue.id == target.id).values(issue_number_text="4B")
        )
        await other.commit()
    await service.run_import(db_session, job.id)
    assert await db_session.scalar(select(LibraryFile.id)) is None
    assert path.read_bytes() == original
    assert "#4A" in file.error_message and "#4B" in file.error_message

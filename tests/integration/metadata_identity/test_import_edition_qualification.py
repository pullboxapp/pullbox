"""Exercise edition-aware ownership with real jobs and isolated library roots."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import event, select

from pullbox.core.exceptions import ValidationError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportSeriesStatus,
)
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.series import SeriesType
from pullbox.schemas.import_job import ConfirmImportRequest, ImportJobCreate
from pullbox.services.import_confirmation import _confirm_matched_files, _load_confirmed_series
from pullbox.services.import_counters import recompute_file_counters
from pullbox.services.import_review_actions import bulk_update_series_selection
from pullbox.services.import_split_series import (
    _load_existing_series_by_comicvine_id,
    _load_existing_series_root_ids,
)
from tests.integration.test_metron_folder_import import _archive, _service, _setup
from tests.unit.test_import_review_actions import (
    _create_imported_series,
    _create_job_row,
    _make_file,
)


async def test_large_import_selection_stays_exact_and_bounded(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory() as session:
        job = await _create_job_row(session)
        other = await _create_imported_series(session, await _create_job_row(session))
        excluded = await _create_imported_series(session, job)
        rows = [
            ImportedSeries(
                import_job_id=job.id,
                raw_series_name=f"Book {n}",
                status=ImportSeriesStatus.MATCHED,
                files_matched=1,
            )
            for n in range(1001)
        ]
        session.add_all(rows)
        await session.flush()
        ids = [row.id for row in rows]
        files = [_make_file(job, row, name=f"{row.id}.cbz") for row in [*rows, excluded]]
        session.add_all(files)
        await session.flush()
        counts = []

        def count_binds(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().startswith("SELECT") and not executemany:
                counts.append(len(parameters))

        event.listen(engine.sync_engine, "before_cursor_execute", count_binds)
        try:
            with pytest.raises(ValidationError, match="do not belong"):
                await bulk_update_series_selection(
                    session, job.id, include_in_import=True, imported_series_ids=[*ids, other.id]
                )
            assert not any(row.selected_for_import for row in rows)
            assert await bulk_update_series_selection(
                session, job.id, include_in_import=True, imported_series_ids=[*ids, ids[0]]
            ) == len(ids)
            confirmed = await _load_confirmed_series(
                session, job.id, ConfirmImportRequest(series_ids=[excluded.id])
            )
            assert {row.id for row in confirmed} == set(ids)
            affected = set()
            await _confirm_matched_files(session, confirmed, affected)
            assert affected == set(ids)
            assert all(f.status == ImportedFileStatus.CONFIRMED for f in files[:-1])
            assert files[-1].status == ImportedFileStatus.MATCHED
            await recompute_file_counters(session, job, series_ids=ids)
            assert all(row.files_matched == 1 and row.files_total == 1 for row in rows)
            assert not await _load_existing_series_by_comicvine_id(session, set(ids))
            assert not await _load_existing_series_root_ids(session, set(ids))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count_binds)
        assert max(counts) <= 999


async def test_large_legacy_import_request_is_scoped_to_its_job(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        job = await _create_job_row(session)
        other = await _create_imported_series(session, await _create_job_row(session))
        selected = await _create_imported_series(session, job)
        request = ConfirmImportRequest(series_ids=[other.id, *range(100000, 149761), selected.id])
        assert await _load_confirmed_series(session, job.id, request) == [selected]
        assert not other.selected_for_import


async def _scan(session, service, root, source):
    job = await service.create_job(
        session,
        ImportJobCreate(
            source_path=str(source), source_type="filesystem", target_library_root_id=root.id
        ),
    )
    await service.start_scan(session, job.id)
    rows = (
        await session.scalars(select(ImportedFile).where(ImportedFile.import_job_id == job.id))
    ).all()
    return job.id, rows


async def _import(session, service, root, source, issue):
    job_id, (row,) = await _scan(session, service, root, source)
    assert row.status == ImportedFileStatus.MATCHED, row.diagnostics
    assert row.matched_issue_id == issue.id
    await service.update_file_selection(session, job_id, row.id, include_in_import=True)
    await service.confirm_import(
        session, job_id, ConfirmImportRequest(series_ids=[row.import_series_id])
    )
    await service.run_import(session, job_id)
    await session.refresh(row)
    assert row.status == ImportedFileStatus.IMPORTED, row.error_message
    await session.refresh(issue)
    assert issue.status == IssueStatus.OWNED
    saved = (
        await session.scalars(select(LibraryFile).where(LibraryFile.issue_id == issue.id))
    ).one()
    assert Path(saved.file_path).is_relative_to(root.path)
    return job_id, saved


EDITION_CASES = [
    (SeriesType.STANDARD, IssueType.ISSUE, "#1", "#001"),
    (SeriesType.ANNUAL, IssueType.ANNUAL, "Annual #1", "Annual"),
    (SeriesType.ONE_SHOT, IssueType.ONE_SHOT, "One-Shot", "One-Shot"),
    (SeriesType.GRAPHIC_NOVEL, IssueType.GN, "Graphic Novel", "GN"),
    (SeriesType.GRAPHIC_NOVEL, IssueType.OGN, "Original Graphic Novel", "OGN"),
    (SeriesType.SPECIAL, IssueType.SPECIAL, "Special", "Special"),
    (SeriesType.DELUXE, IssueType.DELUXE, "Deluxe Edition 1", "Deluxe 01"),
    (SeriesType.COMPENDIUM, IssueType.COMPENDIUM, "Compendium 1", "Compendium 01"),
    (SeriesType.VOLUME, IssueType.VOLUME, "Vol. 1", "Vol 01"),
    (SeriesType.OMNIBUS, IssueType.OMNIBUS, "Omnibus HC Book 2", "Omnibus HC 02"),
]


@pytest.mark.parametrize(("series_type", "kind", "label", "expected"), EDITION_CASES)
async def test_edition_import_repeat_and_rollback(
    identity_probe_db, tmp_path, series_type, kind, label, expected
):
    _, factory, _ = identity_probe_db
    source = tmp_path / "source" / f"Harbor Lights (2024) {label}.cbz"
    original = _archive(source, number="1")
    service = _service()
    async with factory() as session:
        root, series, issue = await _setup(session, tmp_path, number="1")
        series.series_type, issue.issue_type = series_type, kind
        issue.status = IssueStatus.WANTED
        await session.commit()
        job_id, saved = await _import(session, service, root, source.parent, issue)
        target = Path(saved.file_path)
        assert expected in target.name, target.name
        assert target.parent == Path(series.path)
        assert saved.naming_snapshot["issue"]["effective_issue_type"] == kind.value
        assert issue.issue_number == 1
        with ZipFile(target) as comic:
            assert comic.read("page001.jpg") == b"page one"
            assert comic.read("page002.jpg") == b"page two"
        _, (repeated,) = await _scan(session, service, root, source.parent)
        assert repeated.status == ImportedFileStatus.ALREADY_OWNED, repeated.diagnostics
        assert repeated.matched_issue_id == issue.id
        assert not repeated.include_in_import
        assert await service.rollback_import(session, job_id)
        await session.commit()
    async with factory() as session:
        assert (await session.get(Issue, issue.id)).status == IssueStatus.WANTED
        assert await session.scalar(select(LibraryFile.id)) is None
        assert not target.exists()
        assert source.read_bytes() == original
    service._metadata_service._provider.search_series.assert_not_awaited()


async def _pair(session, tmp_path, *, combined):
    sources = {}
    editions = {}
    root, hc, hard = await _setup(session, tmp_path, number="1")
    (tmp_path / "other").mkdir()
    _, tpb, soft = await _setup(
        session,
        tmp_path / "other",
        number="1",
        series_external_id="22",
        issue_external_id="102",
        default_destination=False,
    )
    hc.series_type, hard.issue_type = SeriesType.HARDCOVER, IssueType.HC
    tpb.series_type, soft.issue_type = SeriesType.TPB, IssueType.TPB
    hard.status = soft.status = IssueStatus.WANTED
    await session.commit()
    for tag, issue, sid, iid, binding in [
        ("HC", hard, "21", "101", "hardcover"),
        ("TPB", soft, "22", "102", "trade_paperback"),
    ]:
        folder = tmp_path / "incoming"
        path = (folder if combined else folder / tag) / f"Harbor Lights (2024) {tag} 01.cbz"
        sources[path] = _archive(
            path, number="1", issue_id=iid, series_id=sid, pages=(tag.encode(), b"page two")
        )
        editions[tag] = (issue, path, binding)
    return root, editions, sources


@pytest.mark.parametrize("first", ["HC", "TPB"])
async def test_independent_ownership_of_same_title_year_and_number(
    identity_probe_db, tmp_path, first
):
    _, factory, _ = identity_probe_db
    service = _service()
    async with factory() as session:
        root, editions, sources = await _pair(session, tmp_path, combined=False)
        jobs = {}
        second = "HC" if first == "TPB" else "TPB"
        for tag in (first, second):
            issue, source, binding = editions[tag]
            job_id, placed = await _import(session, service, root, source.parent, issue)
            assert placed.naming_snapshot["publication"]["binding"] == binding
            assert tag in placed.file_name
            jobs[tag] = (job_id, Path(placed.file_path))
        assert jobs[first][1] != jobs[second][1]
        _, rows = await _scan(session, service, root, tmp_path / "incoming")
        assert len(rows) == 2
        for tag, (issue, source, _) in editions.items():
            repeat = next(row for row in rows if row.file_path == str(source))
            assert (repeat.status, repeat.matched_issue_id) == (
                ImportedFileStatus.ALREADY_OWNED,
                issue.id,
            )
            assert not repeat.include_in_import
            with ZipFile(jobs[tag][1]) as cbz:
                assert cbz.read("page001.jpg") == tag.encode()
        survivor = jobs[second][1].read_bytes()
        assert await service.rollback_import(session, jobs[first][0])
        await session.commit()
    async with factory() as session:
        assert (await session.get(Issue, editions[first][0].id)).status == IssueStatus.WANTED
        assert (await session.get(Issue, editions[second][0].id)).status == IssueStatus.OWNED
        assert not jobs[first][1].exists()
        assert jobs[second][1].read_bytes() == survivor
        assert (await session.scalars(select(LibraryFile.issue_id))).all() == [
            editions[second][0].id
        ]
        assert await service.rollback_import(session, jobs[second][0])
        await session.commit()
        assert not jobs[second][1].exists()
        assert await session.scalar(select(LibraryFile.id)) is None
    assert all(path.read_bytes() == data for path, data in sources.items())


async def test_hardcover_and_paperback_arrive_in_one_folder(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    service = _service()
    async with factory() as session:
        root, editions, sources = await _pair(session, tmp_path, combined=True)
        job_id, rows = await _scan(session, service, root, tmp_path / "incoming")
        assert len(rows) == 2
        for issue, path, _ in editions.values():
            row = next(r for r in rows if r.file_path == str(path))
            assert row.status == ImportedFileStatus.MATCHED, row.diagnostics
            assert row.matched_issue_id == issue.id
            await service.update_file_selection(session, job_id, row.id, include_in_import=True)
        groups = sorted({row.import_series_id for row in rows})
        await service.confirm_import(session, job_id, ConfirmImportRequest(series_ids=groups))
        await service.run_import(session, job_id)
        saved = {f.issue_id: f for f in await session.scalars(select(LibraryFile))}
        assert set(saved) == {issue.id for issue, _, _ in editions.values()}
        for tag, (issue, _, binding) in editions.items():
            placed = saved[issue.id]
            assert placed.naming_snapshot["publication"]["binding"] == binding
            with ZipFile(placed.file_path) as cbz:
                assert cbz.read("page001.jpg") == tag.encode()
        assert await service.rollback_import(session, job_id)
        await session.commit()
        assert await session.scalar(select(LibraryFile.id)) is None
        assert all(not Path(f.file_path).exists() for f in saved.values())
    assert all(path.read_bytes() == data for path, data in sources.items())

"""Step 2 describes the work being done, not a provider inferred from an ID."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSourceType,
)
from pullbox.providers.base import SeriesSearchResult
from pullbox.schemas.import_job import ImportJobCreate
from scripts.mylar3_import_fixture import create_minimal_cbz, create_mylar3_db
from tests.integration.test_metron_folder_import import _archive, _service, _setup


@pytest.mark.parametrize("source", ["metron", "gcd", "mylar3"])
async def test_scan_using_saved_ids_does_not_announce_a_comicvine_lookup(
    db_session, tmp_path, source
):
    folder = tmp_path / "source" / "Old Harbor (2020)"
    comic = folder / "Old Harbor 001.cbz"
    if source == "mylar3":
        destination, _, _ = await _setup(db_session, tmp_path)
        create_minimal_cbz(comic)
        database = tmp_path / "mylar.db"
        create_mylar3_db(
            database,
            series=[
                {
                    "ComicID": "900",
                    "ComicName": "Old Harbor",
                    "ComicYear": "2020",
                    "ComicLocation": str(folder),
                    "Total": 1,
                }
            ],
            issues=[
                {
                    "ComicID": "900",
                    "IssueID": "901",
                    "Issue_Number": "1",
                    "Location": comic.name,
                }
            ],
        )
        request = ImportJobCreate(
            source_type="mylar3",
            source_path=str(database),
            mylar3_path_map_confirmed=True,
            target_library_root_id=destination.id,
        )
    else:
        destination, _, _ = await _setup(db_session, tmp_path, namespace=IdentityNamespace(source))
        _archive(comic, primary=source)
        request = ImportJobCreate(
            source_type="filesystem",
            source_path=str(folder.parent),
            target_library_root_id=destination.id,
        )
    original = comic.read_bytes()
    service = _service()
    job = await service.create_job(db_session, request)
    progress = AsyncMock()
    await service.start_scan(db_session, job.id, progress_callback=progress)
    events = [call.args[0] for call in progress.await_args_list if call.args[0].phase == "matching"]
    assert events
    assert all("ComicVine" not in (e.message or "") for e in events)
    assert all("ComicVine" not in (e.current_item_stage_label or "") for e in events)
    if source == "mylar3":
        assert any(
            "Mylar" in (e.message or "") and e.current_series == "Old Harbor" for e in events
        )
    else:
        assert any("local" in (e.message or "") for e in events)
    row = (await db_session.scalars(select(ImportedFile))).one()
    assert row.status == ImportedFileStatus.MATCHED
    assert comic.read_bytes() == original
    provider = service._metadata_service._provider
    provider.search_series.assert_not_awaited()
    provider.search_series_globally.assert_not_awaited()
    provider.get_series.assert_not_awaited()
    provider.get_issues_for_series.assert_not_awaited()


@pytest.mark.parametrize("local", [False, True])
async def test_title_search_progress_names_the_catalog_actually_used(db_session, local):
    job = ImportJob(
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.MATCHING,
        source_path="/example/mylar.db",
    )
    db_session.add(job)
    await db_session.flush()
    group = ImportedSeries(import_job_id=job.id, raw_series_name="Saga", raw_year=2012)
    db_session.add(group)
    await db_session.commit()
    service = _service()
    provider = service._metadata_service._provider
    provider.is_local_catalog = local
    candidate = SeriesSearchResult("46568", "Saga", 2012, "Image", 60, None, None, None)
    provider.search_series.return_value = [candidate]
    provider.search_series_globally.return_value = ([candidate], 1)
    progress = AsyncMock()
    await service._run_matching(db_session, job, progress_callback=progress)

    source = "the local ComicVine catalog" if local else "ComicVine"
    assert any(
        call.args[0].message == f"Matching Saga against {source} (series 1/1)..."
        for call in progress.await_args_list
    )
    if local:
        provider.search_series_globally.assert_awaited_once()
        provider.search_series.assert_not_awaited()
    else:
        provider.search_series.assert_awaited_once()
    assert group.cv_id == 46568

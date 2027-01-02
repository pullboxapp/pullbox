"""Approve only the reviewed import files. No live providers or worker dispatch."""

from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, LibraryRoot, Series, SystemConfig
from pullbox.models.import_job import (
    ImportedFile,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.import_managed_copy_preflight import (
    ManagedCopyPreflightError,
    ManagedCopyPreflightFailure,
)
from pullbox.services.import_service import ImportService
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.metadata_identity.test_import_paired_pipeline import stage_pipeline_import

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


@pytest.fixture
def dispatch(monkeypatch):
    mock = Mock()
    monkeypatch.setattr("pullbox.tasks.import_task.trigger_import_execute", mock)
    return mock


async def stage(factory, tmp_path, monkeypatch, *, in_place=False, mylar=False, search=False):
    async with factory.begin() as session:
        await session.merge(
            SystemConfig(key="search_on_add_default", value=str(search).lower(), value_type="bool")
        )
    j, originals, destination, service, _ = await stage_pipeline_import(
        factory,
        tmp_path,
        monkeypatch,
        in_place=in_place,
        source_type=ImportSourceType.MYLAR3 if mylar else ImportSourceType.FILESYSTEM,
    )
    async with factory.begin() as session:
        group = await session.scalar(select(ImportedSeries))
        await service.update_series_selection(session, j, group.id, include_in_import=True)
        ids = list(await session.scalars(select(ImportedFile.id).order_by(ImportedFile.id)))
        assert len(ids) == 2
    return j, originals, destination, service, ids


def approve(plan):
    return {
        "confirmation": plan["confirmation"],
        "confirm": True,
        "file_ids": plan["file_ids"],
        "confirm_files": True,
        "confirm_conversion": plan["conversion"],
        "confirm_xml": plan["xml"],
        "confirm_acquisition": plan["requires_acquisition_confirmation"],
    }


@pytest.mark.parametrize("mylar", [False, True])
@pytest.mark.parametrize("in_place", [False, True])
async def test_review_and_run_exact_files(
    sec_db, api, dispatch, tmp_path, monkeypatch, mylar, in_place
):
    j, originals, destination, service, ids = await stage(
        sec_db, tmp_path, monkeypatch, mylar=mylar, in_place=in_place
    )
    async with sec_db.begin() as s:
        await service.update_file_selection(s, j, ids[1], include_in_import=False)
    url = f"/{j}/execute"
    await api(url + "/preview", {}, status=403)
    plan = await api(url + "/preview", {}, key="execution")
    assert plan["file_ids"] == ids[:1] and plan["source_preserved"]
    assert plan["handling"] == ("in_place" if in_place else "managed_copy")
    assert plan["xml"] == plan["conversion"] == (not in_place)
    assert not plan["requires_acquisition_confirmation"]
    assert str(tmp_path) not in str(plan)
    async with sec_db() as s:
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.REVIEW
    assert not list(destination.iterdir())
    dispatch.assert_not_called()
    body = approve(plan)
    await api(url + "/confirm", body, status=403)
    await api(url + "/confirm", body, key="acquire", status=409)
    for name in ("confirm", "confirm_files", "confirm_conversion", "confirm_xml"):
        if body[name]:
            await api(url + "/confirm", {**body, name: False}, key="execution", status=422)
    await api(url + "/confirm", {**body, "file_ids": ids}, key="execution", status=409)
    await api(url + "/confirm", {**body, "monitored": True}, key="execution", status=422)
    dispatch.assert_not_called()
    result = await api(url + "/confirm", body, key="execution", status=202)
    assert result["id"] == j and result["status"] == "importing"
    await api(url + "/confirm", body, key="execution", status=409)
    dispatch.assert_called_once_with(j)
    async with sec_db() as s:
        await service.run_import(s, j)
        await s.commit()
    async with sec_db() as s:
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.COMPLETED
        files = list(await s.scalars(select(LibraryFile)))
        assert (
            len(files) == 1 and (await s.get(ImportedFile, ids[0])).library_file_id == files[0].id
        )
        assert not (await s.get(ImportedFile, ids[1])).library_file_id
        assert (files[0].storage_mode == LibraryFileStorageMode.REFERENCED) == in_place
    assert all(path.read_bytes() == data for path, data in originals.items())


@pytest.mark.parametrize(
    "change", ["selection", "root", "source", "policy", "target", "safety", "arc"]
)
async def test_changed_execution_rejected_without_partial_confirmation(
    sec_db, api, dispatch, tmp_path, monkeypatch, change
):
    j, originals, destination, service, ids = await stage(sec_db, tmp_path, monkeypatch)
    url = f"/{j}/execute"
    plan = await api(url + "/preview", {}, key="acquire")
    assert plan["file_ids"] == ids
    async with sec_db.begin() as s:
        job = await s.get(ImportJob, j)
        file = await s.get(ImportedFile, ids[0])
        if change == "selection":
            await service.update_file_selection(s, j, ids[0], include_in_import=False)
        elif change == "root":
            (await s.get(LibraryRoot, job.target_library_root_id)).path = str(tmp_path)
        elif change == "source":
            next(iter(originals)).write_bytes(b"replaced")
        elif change == "policy":
            (await s.get(SystemConfig, "search_on_add_default")).value = "true"
        elif change == "target":
            file.matched_issue_cv_id = 999
        elif change == "safety":
            file.diagnostics = {"safety_exception": {"allowed_once": True}}
        else:
            job.story_arc_materialization_requested = True
    await api(url + "/confirm", approve(plan), key="acquire", status=409)
    if change in {"safety", "arc", "source"}:
        await api(url + "/preview", {}, key="acquire", status=409)
    async with sec_db() as s:
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.REVIEW
        assert not await s.scalar(select(LibraryFile))
    dispatch.assert_not_called()
    assert not list(destination.iterdir())


async def test_search_and_xml_implied_conversion_require_distinct_approvals(
    sec_db, api, dispatch, tmp_path, monkeypatch
):
    j, *_ = await stage(sec_db, tmp_path, monkeypatch, search=True)
    async with sec_db.begin() as s:
        (await s.get(SystemConfig, "convert_to_preferred_format_on_import")).value = "false"
    url = f"/{j}/execute"
    await api(url + "/preview", {}, key="execution", status=403)
    plan = await api(url + "/preview", {}, key="acquire")
    assert plan["requires_acquisition_confirmation"] and plan["search_on_add"]
    assert plan["xml"] and plan["conversion"]
    body = approve(plan)
    for name in ("confirm_xml", "confirm_conversion", "confirm_acquisition"):
        await api(url + "/confirm", {**body, name: False}, key="acquire", status=422)
    await api(url + "/confirm", body, key="execution", status=403)
    dispatch.assert_not_called()
    await api(url + "/confirm", body, key="acquire", status=202)
    dispatch.assert_called_once_with(j)


async def test_existing_series_requires_an_unowned_issue_in_the_same_series(
    sec_db, api, dispatch, tmp_path, monkeypatch
):
    j, _, _, service, ids = await stage(sec_db, tmp_path, monkeypatch)
    url = f"/{j}/execute"
    before = await api(url + "/preview", {}, key="execution")
    async with sec_db.begin() as s:
        existing = Series(title="Example", sort_title="example", comicvine_id=123)
        s.add(existing)
        await s.flush()
        issue = Issue(
            series_id=existing.id, issue_number=1, comicvine_id=457, status=IssueStatus.WANTED
        )
        s.add(issue)
        await s.flush()
        target = issue.id
    await api(url + "/confirm", approve(before), key="execution", status=409)
    async with sec_db.begin() as s:
        group = await s.scalar(select(ImportedSeries))
        group.status = ImportSeriesStatus.DUPLICATE
        group.series_id = existing.id
        group.selected_for_import = False
        file = await s.get(ImportedFile, ids[0])
        file.matched_issue_id = target
        await service.update_file_selection(s, j, file.id, include_in_import=True)
        await service.update_file_selection(s, j, ids[1], include_in_import=False)
    plan = await api(url + "/preview", {}, key="execution")
    assert plan["file_ids"] == ids[:1]
    async with sec_db.begin() as s:
        (await s.get(Issue, target)).status = IssueStatus.OWNED
    await api(url + "/confirm", approve(plan), key="execution", status=409)
    await api(url + "/preview", {}, key="execution", status=409)
    dispatch.assert_not_called()
    async with sec_db.begin() as s:
        (await s.get(Issue, target)).status = IssueStatus.WANTED
    eligible = await api(url + "/preview", {}, key="execution")
    await api(url + "/confirm", approve(eligible), key="execution", status=202)
    dispatch.assert_called_once_with(j)


async def test_preflight_does_not_consume_selections_or_dispatch(
    sec_db, api, dispatch, tmp_path, monkeypatch
):
    j, *_ = await stage(sec_db, tmp_path, monkeypatch)
    url = f"/{j}/execute"
    plan = await api(url + "/preview", {}, key="execution")
    error = ManagedCopyPreflightError(
        ManagedCopyPreflightFailure.CAPACITY_INSUFFICIENT, "private-source"
    )
    preflight = AsyncMock(side_effect=error)
    monkeypatch.setattr(
        "pullbox.services.import_confirmation.validate_managed_copy_preflight", preflight
    )
    await api(url + "/confirm", approve(plan), key="execution", status=409)
    preflight.assert_awaited_once()
    dispatch.assert_not_called()
    async with sec_db() as s:
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.REVIEW
        assert (await s.scalar(select(ImportedSeries))).selected_for_import
    assert (await api(url + "/preview", {}, key="execution"))["file_ids"] == plan["file_ids"]


async def test_policy_drift_inside_shared_confirmation_rolls_back(
    sec_db, api, dispatch, tmp_path, monkeypatch
):
    j, *_ = await stage(sec_db, tmp_path, monkeypatch)
    url = f"/{j}/execute"
    plan = await api(url + "/preview", {}, key="execution")
    original = ImportService.confirm_import

    async def changed(*args, **kwargs):
        result = await original(*args, **kwargs)
        result.search_on_add = True
        return result

    monkeypatch.setattr(ImportService, "confirm_import", changed)
    await api(url + "/confirm", approve(plan), key="execution", status=409)
    async with sec_db() as s:
        job = await s.get(ImportJob, j)
        assert job.status == ImportJobStatus.REVIEW and not job.search_on_add
        assert (await s.scalar(select(ImportedSeries))).selected_for_import
    dispatch.assert_not_called()

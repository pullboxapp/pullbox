"""API scan admission and delivery on disposable files with a fixture provider."""

import json
from pathlib import Path
from time import monotonic
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.exceptions import ValidationError
from pullbox.models import LibraryFile, LibraryRoot, SystemConfig
from pullbox.models.import_job import ImportedFile, ImportJob, ImportJobStatus, ImportSourceType
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.metadata_identity.test_import_paired_pipeline import prepare_pipeline_import

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


@pytest.fixture
def dispatch(monkeypatch):
    scan = Mock()
    monkeypatch.setattr("pullbox.tasks.import_task.trigger_import_scan", scan)
    monkeypatch.setattr(
        "pullbox.tasks.import_task.trigger_import_execute",
        Mock(side_effect=AssertionError("unexpected execution")),
    )
    configure(monkeypatch, {})
    try:
        yield scan
    finally:
        get_settings.cache_clear()


def configure(monkeypatch, aliases):
    monkeypatch.setenv("PULLBOX_API_IMPORT_SOURCES", json.dumps(aliases))
    get_settings.cache_clear()


async def prepare(sec_db, tmp_path, monkeypatch, *, in_place=False):
    request, originals, destination, service, provider = await prepare_pipeline_import(
        sec_db, tmp_path, monkeypatch, source_type=ImportSourceType.FILESYSTEM, in_place=in_place
    )
    source = Path(request.source_path)
    configure(monkeypatch, {"incoming": str(source)})
    body = {
        "source": "incoming",
        "handling": request.file_handling_mode.value,
        "files": [path.resolve().relative_to(source).as_posix() for path in originals],
    }
    if not in_place:
        body["target_library_root_id"] = request.target_library_root_id
    return body, originals, destination, service, provider


async def review(api, body):
    preview = await api("/scan/preview", body, key="execution")
    assert preview["source"] == "incoming" and preview["handling"] == body["handling"]
    assert preview["provider_matching"] is True
    assert [file["name"] for file in preview["files"]] == [Path(p).name for p in body["files"]]
    assert preview["source_bytes"] == sum(file["size_bytes"] for file in preview["files"])
    return {
        **body,
        "confirmation": preview["confirmation"],
        "confirm": True,
        "confirm_provider_matching": True,
    }


@pytest.mark.parametrize("in_place", [False, True])
async def test_exact_scan_stops_at_review_without_writing_or_acquiring(
    api, sec_db, dispatch, tmp_path, monkeypatch, in_place
):
    assert await api("/sources", key="execution") == {"sources": []}
    body, originals, destination, service, provider = await prepare(
        sec_db, tmp_path, monkeypatch, in_place=in_place
    )
    async with sec_db.begin() as s:
        await s.merge(SystemConfig(key="search_on_add_default", value="true", value_type="bool"))
    assert await api("/sources", key="execution") == {"sources": ["incoming"]}
    body["files"] = body["files"][1:]
    approval = await review(api, body)
    async with sec_db() as s:
        assert await s.scalar(select(ImportJob)) is None
    dispatch.assert_not_called()
    result = await api("/scan/confirm", approval, key="execution", status=202)
    j = result["id"]
    provider.search_series.assert_not_called()
    provider.get_series.assert_not_called()
    provider.get_issues_for_series.assert_not_called()
    assert result["status"] == "pending" and not result["controls"]
    dispatch.assert_called_once_with(j)
    async with sec_db() as s:
        job = await s.get(ImportJob, j)
        assert not job.monitored and not job.search_on_add
        assert job.selected_file_paths == [str(list(originals)[1].resolve())]
        await service.start_scan(s, j)
        await s.commit()
        assert job.status == ImportJobStatus.REVIEW
        assert (await s.get(SystemConfig, "search_on_add_default")).value == "true"
        assert await s.scalar(select(LibraryFile)) is None
    data = await api(f"/{j}/files", key="read")
    assert data["total"] == 1 and data["items"][0]["file_name"] == list(originals)[1].name
    assert data["items"][0]["status"] == "matched"
    async with sec_db.begin() as s:
        await service.update_series_selection(
            s, j, data["items"][0]["series_id"], include_in_import=True
        )
    await api(f"/{j}/execute/preview", {}, key="execution", status=403)
    execution = await api(f"/{j}/execute/preview", {}, key="acquire")
    assert execution["file_ids"] == [data["items"][0]["id"]]
    assert execution["requires_acquisition_confirmation"] and execution["search_on_add"]
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    assert not list(destination.iterdir())
    await api("/scan/confirm", approval, key="execution", status=409)
    await api("/scan/preview", body, key="execution", status=409)
    dispatch.assert_called_once_with(j)


async def test_scan_requires_same_key_scopes_flags_and_exact_selection(
    api, sec_db, dispatch, tmp_path, monkeypatch
):
    body, *_ = await prepare(sec_db, tmp_path, monkeypatch)
    for key in ("read", "both", "write"):
        await api("/sources", key=key, status=403)
        await api("/scan/preview", body, key=key, status=403)
    approval = await review(api, body)
    await api("/scan/confirm", approval, key="both", status=403)
    await api("/scan/confirm", approval, key="acquire", status=409)
    for field in ("confirm", "confirm_provider_matching"):
        await api("/scan/confirm", {**approval, field: False}, key="execution", status=422)
    for field in (
        "source_path",
        "monitored",
        "search_on_add",
        "mylar3_path_map",
        "story_arc_import_requested",
        "safety_exception",
    ):
        await api("/scan/preview", {**body, field: True}, key="execution", status=422)
    await api(
        "/scan/confirm", {**approval, "files": body["files"][:1]}, key="execution", status=409
    )
    assert not dispatch.called
    async with sec_db() as s:
        assert await s.scalar(select(ImportJob)) is None


async def test_disallowed_sources_do_not_expose_paths(api, sec_db, dispatch, tmp_path, monkeypatch):
    body, originals, *_ = await prepare(sec_db, tmp_path, monkeypatch)
    first = next(iter(originals))
    root = tmp_path / "source"
    (root / "link.cbz").symlink_to(first)
    (root / "linked").symlink_to(first.parent, target_is_directory=True)
    (root / "other.txt").write_bytes(b"example")
    for files in (
        [],
        [""],
        [str(first)],
        ["../secret-data.cbz"],
        ["A\\B.cbz"],
        [".hidden/test.cbz"],
        [body["files"][0]] * 2,
    ):
        await api("/scan/preview", {**body, "files": files}, key="execution", status=422)
    for files in (
        ["link.cbz"],
        ["linked/" + first.name],
        ["other.txt"],
        ["missing.cbz"],
        [body["files"][0], "missing.cbz"],
    ):
        await api("/scan/preview", {**body, "files": files}, key="execution", status=409)
    configure(monkeypatch, {})
    await api("/scan/preview", body, key="execution", status=409)
    dispatch.assert_not_called()


async def test_expired_and_competing_scan_approvals(api, sec_db, dispatch, tmp_path, monkeypatch):
    body, *_ = await prepare(sec_db, tmp_path, monkeypatch)
    expired = await review(api, body)
    with monkeypatch.context() as clock:
        clock.setattr("pullbox.services.api_acquisition.monotonic", lambda: monotonic() + 601)
        await api("/scan/confirm", expired, key="execution", status=409)
    first = await review(api, body)
    second = await review(api, body)
    result = await api("/scan/confirm", first, key="execution", status=202)
    await api("/scan/confirm", second, key="execution", status=409)
    async with sec_db.begin() as s:
        jobs = list(await s.scalars(select(ImportJob)))
        assert len(jobs) == 1
        jobs[0].status = ImportJobStatus.CANCELLED
    await api("/scan/confirm", first, key="execution", status=409)
    dispatch.assert_called_once_with(result["id"])


@pytest.mark.parametrize("change", ["disabled", "nested"])
async def test_in_place_requires_one_reference_root_per_file(
    api, sec_db, dispatch, tmp_path, monkeypatch, change
):
    body, originals, *_ = await prepare(sec_db, tmp_path, monkeypatch, in_place=True)
    approval = await review(api, body)
    async with sec_db.begin() as s:
        if change == "nested":
            s.add(
                LibraryRoot(
                    name="Overlapping root",
                    path=str(next(iter(originals)).parent.resolve()),
                    enabled=True,
                    allow_referenced_registrations=True,
                )
            )
        else:
            source = await s.scalar(
                select(LibraryRoot).where(LibraryRoot.name == "Read-only source")
            )
            source.allow_referenced_registrations = False
    await api("/scan/confirm", approval, key="execution", status=409)
    await api("/scan/preview", body, key="execution", status=409)
    dispatch.assert_not_called()


@pytest.mark.parametrize("change", ["file", "alias", "root", "extension"])
async def test_confirmation_rechecks_source_and_policy(
    api, sec_db, dispatch, tmp_path, monkeypatch, change
):
    body, originals, *_ = await prepare(sec_db, tmp_path, monkeypatch)
    approval = await review(api, body)
    if change == "file":
        next(iter(originals)).write_bytes(b"changed")
    elif change == "alias":
        configure(monkeypatch, {})
    elif change == "root":
        async with sec_db.begin() as s:
            (await s.get(LibraryRoot, body["target_library_root_id"])).allow_managed_writes = False
    else:
        async with sec_db.begin() as s:
            await s.merge(
                SystemConfig(key="allowed_import_extensions", value=".cbr", value_type="string")
            )
    await api("/scan/confirm", approval, key="execution", status=409)
    dispatch.assert_not_called()
    async with sec_db() as s:
        assert await s.scalar(select(ImportJob)) is None


@pytest.mark.parametrize("change", ["alias", "selection", "file"])
async def test_worker_never_falls_back_to_directory_scan(
    api, sec_db, dispatch, tmp_path, monkeypatch, change
):
    body, originals, _, service, _ = await prepare(sec_db, tmp_path, monkeypatch)
    result = await api("/scan/confirm", await review(api, body), key="execution", status=202)
    j = result["id"]
    if change == "alias":
        configure(monkeypatch, {})
    elif change == "selection":
        async with sec_db.begin() as s:
            (await s.get(ImportJob, j)).selected_file_paths = []
    else:
        next(iter(originals)).unlink()
    async with sec_db() as s:
        with pytest.raises(ValidationError, match="reviewed scan"):
            await service.start_scan(s, j)
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.FAILED
        assert await s.scalar(select(ImportedFile)) is None

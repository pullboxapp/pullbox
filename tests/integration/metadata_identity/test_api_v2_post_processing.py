"""API post-processing actions operate on disposable retained files, never clients."""

import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.auth_service import AuthService
from tests.integration.metadata_identity.test_direct_metadata_recovery import _review_case
from tests.integration.metadata_identity.test_direct_paired_metadata import no_global_sync
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)
from tests.integration.metadata_identity.test_download_publication_recovery import (
    interrupted_download,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures(paired_download_setting.__name__)
BASE = "/api/v2/post-processing"


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
def triggers(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "pullbox.tasks.download_task._trigger_process_completed_now", lambda: calls.append("queued")
    )
    return calls


@pytest.fixture
async def call(sec_db, sec_user, unauthenticated_client, tmp_path, triggers):
    keys = {}
    grants = (ApiScope.READ, ApiScope.ACQUISITION, ApiScope.LIBRARY, ApiScope.METADATA)
    async with sec_db.begin() as s:
        for name, n in (("read", 1), ("search", 2), ("recover", 3), ("write", 4), ("other", 4)):
            raw, _ = await AuthService.generate_api_key(s, sec_user.id, name, scopes=grants[:n])
            keys[name] = {"X-API-Key": raw}

    async def request(path, body=None, *, key="write", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST", BASE + path, headers=keys[key], json=body
        )
        assert response.status_code == status, (path, response.text[:250])
        for secret in (
            str(tmp_path),
            "test://",
            "pullbox-direct://",
            "secret-token",
            "private-path",
            "review_key",
            "claim_token",
            "source_signature",
            "content_digest",
            "error_message",
        ):
            assert secret not in response.text
        return response.json()

    return request


async def test_queue_and_history_follow_exact_download(call, sec_db, tmp_path):
    did, iid, _ = await completed_download(sec_db, tmp_path, torrent=True)
    queue = await call("/queue", key="read")
    assert queue["total"] == 1
    row = queue["items"][0]
    assert row["id"] == did and row["issue_id"] == iid and row["issue_number_text"] == "50-X"
    assert row["result"] == "active" and not row["actions"]
    assert (await call("/history"))["total"] == 0
    await drain(sec_db)
    assert (await call("/queue"))["total"] == 0
    imported = await call("/history?result=imported&q=Canonical%20series%20%2350-X&limit=1")
    assert imported["total"] == 1 and imported["items"][0]["result"] == "imported"
    assert (await call(f"/{did}")) == imported["items"][0]
    assert (await call("/history?result=failed"))["total"] == 0
    await call("/history?result=unknown", status=422)
    await call("/queue?limit=201", status=422)
    await call(f"/{did}/files/preview", {"action": "retry"}, status=409)


async def retained(factory, tmp_path):
    did, iid, source = await completed_download(factory, tmp_path, torrent=True, conflict=True)
    await drain(factory)
    async with factory() as db:
        row = await db.get(DownloadHistory, did)
        return did, iid, source, Path(row.final_path)


def approve(review, **options):
    return {"action": review["action"], "confirmation": review["confirmation"], **options}


async def test_dismiss_only_the_selected_review(call, sec_db, tmp_path, triggers):
    did, _, source, path = await retained(sec_db, tmp_path)
    original = path.read_bytes()
    row = await call(f"/{did}", key="read")
    assert row["intervention_id"] and "dismiss" in row["actions"]
    url = f"/{did}/recovery"
    await call(url + "/preview", {"action": "dismiss"}, key="search", status=403)
    preview = await call(url + "/preview", {"action": "dismiss"}, key="recover")
    body = approve(preview, confirm=True)
    await call(url + "/confirm", body, key="read", status=403)
    await call(url + "/confirm", body, key="other", status=409)
    await call(url + "/confirm", body | {"confirm": 1}, key="recover", status=422)
    await call(url + "/confirm", body | {"action": "finish"}, key="recover", status=409)
    await call(url + "/confirm", body, key="recover")
    await call(url + "/confirm", body, key="recover", status=409)
    report = await call(f"/{did}")
    assert report["result"] == "failed" and report["dismissed"] and not report["actions"]
    async with sec_db() as db:
        assert (
            await db.get(PendingMatch, row["intervention_id"])
        ).status == PendingMatchStatus.REJECTED
        assert (await db.get(DownloadHistory, did)).error_message
    assert path.read_bytes() == original == source.read_bytes() and not triggers


@pytest.mark.parametrize("change", ["none", "registration", "claim", "file", "dismiss"])
async def test_file_metadata_rechecks_review_and_xml(call, sec_db, tmp_path, triggers, change):
    did, _, source, path = await retained(sec_db, tmp_path)
    original = source.read_bytes()
    url = f"/{did}/files"
    action = {"action": "metadata"}
    await call(url + "/preview", action, key="recover", status=403)
    first = await call(url + "/preview", action)
    assert first["conflicts"] and not first["ready"] and not first["confirmation"]
    choices = {"series.issue_count": "library"}
    preview = await call(url + "/preview", action | {"choices": choices})
    assert preview["ready"] and preview["confirmation"]
    body = approve(preview, confirm_write=True, choices=choices)
    await call(url + "/confirm", body, key="recover", status=403)
    await call(url + "/confirm", body, key="other", status=409)
    await call(url + "/confirm", body | {"confirm_write": False}, status=422)
    await call(url + "/confirm", body | {"choices": {}}, status=409)
    await call(url + "/confirm", body | {"confirm_size": True}, status=409)
    await call(url + "/confirm", body | {"path": str(path)}, status=422)
    if change == "file":
        with ZipFile(path, "a") as comic:
            comic.writestr("extra.jpg", b"extra")
    if change == "dismiss":
        dismiss = await call(f"/{did}/recovery/preview", {"action": "dismiss"})
        await call(f"/{did}/recovery/confirm", approve(dismiss, confirm=True))
    async with sec_db.begin() as db:
        if change == "registration":
            (await db.scalar(select(LibraryFile))).naming_snapshot = {}
        if change == "claim":
            (await db.get(DownloadHistory, did)).post_processing_claim_token = "secret-token"
    if change != "none":
        before = path.read_bytes()
        await call(url + "/confirm", body, status=409)
        assert not triggers and path.read_bytes() == before
        return
    await call(url + "/confirm", body, status=202)
    await call(url + "/confirm", body, status=409)
    assert len(triggers) == 1 and path.read_bytes() == original
    await drain(sec_db)
    assert (await call(f"/{did}"))["result"] == "imported"
    with ZipFile(path) as comic:
        assert {"ComicInfo.xml", "MetronInfo.xml"} <= set(comic.namelist())
    assert source.read_bytes() == original


@pytest.mark.parametrize("changed", [True, False])
async def test_exact_size_exception_without_limit_change(call, sec_db, tmp_path, changed, triggers):
    did, _, source = await completed_download(sec_db, tmp_path)
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"a" * (1024 * 1024 + 16))
    async with sec_db.begin() as db:
        (await db.get(DownloadHistory, did)).download_client = DownloadClientType.SABNZBD
        db.add(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
    await drain(sec_db)
    url = f"/{did}/files"
    review = await call(url + "/preview", {"action": "allow_size"})
    assert review["expanded_bytes"] == 1024 * 1024 + 16 and review["limit_bytes"] == 1024 * 1024
    body = approve(review, confirm_write=True)
    await call(url + "/confirm", body, status=409)
    if changed:
        with ZipFile(source, "w") as archive:
            archive.writestr("page.jpg", b"b" * (1024 * 1024 + 16))
    body["confirm_size"] = True
    await call(url + "/confirm", body, status=409 if changed else 202)
    await call(url + "/confirm", body, status=409)
    await drain(sec_db)
    async with sec_db() as db:
        assert (await db.get(SystemConfig, "archive_size_limit_mb")).value == "1"
        assert bool((await db.get(DownloadHistory, did)).imported_at) is not changed
    assert len(triggers) == int(not changed)


async def test_finish_validates_published_copy_without_rewriting(call, sec_db, tmp_path, triggers):
    did, path, _ = await interrupted_download(sec_db, tmp_path)
    before = path.read_bytes(), path.stat().st_mtime_ns
    url = f"/{did}/recovery"
    assert (await call(f"/{did}"))["actions"] == ["finish"]
    review = await call(url + "/preview", {"action": "finish"})
    await call(url + "/confirm", approve(review, confirm=True))
    assert (await call(f"/{did}"))["result"] == "imported"
    assert before == (path.read_bytes(), path.stat().st_mtime_ns) and not triggers


@pytest.mark.usefixtures(no_global_sync.__name__)
@pytest.mark.parametrize("dismiss", [True, False])
async def test_direct_recovery_uses_exact_pending_id(
    call, sec_db, tmp_path, monkeypatch, dismiss, triggers
):
    from pullbox.api.v1 import intervention_metadata
    from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
    from pullbox.utilities.job_queue import JobQueueManager
    from pullbox.utilities.models import JobType, UtilityJob

    pending, _, _, source = await _review_case(sec_db, tmp_path)
    original = source.read_bytes()
    async with sec_db() as db:
        did = await db.scalar(select(DownloadHistory.id))
    row = await call(f"/{did}")
    assert row["intervention_id"] == pending
    if dismiss:
        review = await call(f"/{did}/recovery/preview", {"action": "dismiss"})
        await call(f"/{did}/recovery/confirm", approve(review, confirm=True))
        assert (await call(f"/{did}"))["dismissed"]
    else:
        manager = JobQueueManager(sec_db)
        manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
        monkeypatch.setattr(intervention_metadata, "_get_manager", lambda: manager)
        monkeypatch.setattr(intervention_metadata, "_schedule_dispatch", lambda _: None)
        choices = {"series.issue_count": "library"}
        review = await call(f"/{did}/files/preview", {"action": "metadata", "choices": choices})
        body = approve(review, choices=choices, confirm_write=True)
        result = await call(f"/{did}/files/confirm", body, status=202)
        async with sec_db() as db:
            assert (await db.scalar(select(UtilityJob))).id == result["job_id"]
        await manager.dispatch_next()
        assert (await call(f"/{did}"))["result"] == "imported"
    assert not triggers and source.read_bytes() == original


@pytest.mark.parametrize("change", ["none", "file", "replacement"])
async def test_retry_only_retained_processing(call, sec_db, tmp_path, triggers, change):
    did, _, source = await completed_download(sec_db, tmp_path, torrent=True)
    async with sec_db.begin() as db:
        row = await db.get(DownloadHistory, did)
        row.state = DownloadState.FAILED
        row.error_message = "Failed to process private-path"
    url = f"/{did}/files"
    review = await call(url + "/preview", {"action": "retry"})
    body = approve(review, confirm_write=True)
    if change == "file":
        with ZipFile(source, "a") as comic:
            comic.writestr("extra.jpg", b"extra")
    if change == "replacement":
        async with sec_db.begin() as db:
            (await db.get(DownloadHistory, did)).replace_existing_file = True
    await call(url + "/confirm", body, status=202 if change == "none" else 409)
    await call(url + "/confirm", body, status=409)
    assert len(triggers) == int(change == "none")
    if change == "none":
        await drain(sec_db)
        assert (await call(f"/{did}"))["result"] == "imported"


async def test_durable_progress_and_nonprocessing_exclusions(call, sec_db, tmp_path):
    from types import SimpleNamespace

    from pullbox.services.post_processing_operation_progress import (
        project_post_processing_operation_progress,
    )

    did, _, _ = await completed_download(sec_db, tmp_path, torrent=True)
    async with sec_db.begin() as db:
        row = await db.get(DownloadHistory, did)
        row.state = DownloadState.POST_PROCESSING
        await project_post_processing_operation_progress(
            db,
            row,
            SimpleNamespace(
                phase="transferring_file",
                phase_label="private-path",
                transfer_done_bytes=32,
                transfer_total_bytes=128,
                transfer_speed_bytes=8,
                transfer_eta_seconds=12,
            ),
        )
    assert (await call("/queue?client=nzbget"))["total"] == 0
    item = (await call("/queue?client=qbittorrent"))["items"][0]
    progress = item["progress"]
    assert progress["phase"] == "transferring_file"
    assert (progress["done_bytes"], progress["total_bytes"]) == (32, 128)
    assert (progress["bytes_per_second"], progress["eta_seconds"]) == (8, 12)
    async with sec_db.begin() as db:
        row = await db.get(DownloadHistory, did)
        row.state = DownloadState.FAILED
        row.error_message = "Cancelled by user"
    assert not (await call("/queue"))["items"]
    assert not (await call("/history"))["items"]
    await call(f"/{did}", status=404)
    await call(f"/{did}/files/preview", {"action": "retry"}, status=404)


async def test_expired_review_does_not_queue(call, sec_db, tmp_path, triggers, monkeypatch):
    from itsdangerous import TimestampSigner

    did, _, source = await completed_download(sec_db, tmp_path, torrent=True)
    async with sec_db.begin() as db:
        (await db.get(DownloadHistory, did)).state = DownloadState.FAILED
    url = f"/{did}/files"
    before = source.read_bytes()
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 10000)
    review = await call(url + "/preview", {"action": "retry"})
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 10901)
    await call(url + "/confirm", approve(review, confirm_write=True), status=409)
    assert not triggers and source.read_bytes() == before
    assert (await call(f"/{did}"))["result"] == "failed"


async def test_limit_changed_during_inspection_requires_new_review(
    call, sec_db, tmp_path, monkeypatch, triggers
):
    from pullbox.services import api_post_processing

    did, _, _ = await completed_download(sec_db, tmp_path, torrent=True)
    async with sec_db.begin() as db:
        (await db.get(DownloadHistory, did)).state = DownloadState.FAILED
    url = f"/{did}/files"
    review = await call(url + "/preview", {"action": "retry"})
    prepare = api_post_processing.prepare

    async def change_limit(*args, **kwargs):
        plan = await prepare(*args, **kwargs)
        async with sec_db.begin() as db:
            await db.merge(SystemConfig(key="archive_size_limit_mb", value="17", value_type="int"))
        return plan

    monkeypatch.setattr(api_post_processing, "prepare", change_limit)
    await call(url + "/confirm", approve(review, confirm_write=True), status=409)
    assert not triggers and (await call(f"/{did}"))["result"] == "failed"

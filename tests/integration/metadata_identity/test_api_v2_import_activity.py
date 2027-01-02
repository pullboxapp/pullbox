"""Import activity reports durable state without exposing worker payloads."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.models.import_job import (
    ImportedFile,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobLog,
    ImportJobStatus,
    ImportSourceType,
)
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.metadata_identity.test_api_v2_imports import seed
from tests.integration.metadata_identity.test_import_paired_pipeline import run_pipeline_import

pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize("in_place", [True, False])
@pytest.mark.usefixtures("paired_import_writer_setting")
async def test_completed_job_activity_and_file_history(
    api, sec_db, tmp_path, monkeypatch, in_place
):
    j, originals, _, _, _, _ = await run_pipeline_import(
        sec_db, tmp_path, monkeypatch, source_type=ImportSourceType.FILESYSTEM, in_place=in_place
    )
    details = await api(f"/{j}/activity", key="read")
    assert details["job"]["status"] == "completed"
    assert details["job"]["file_counts"] == {"imported": 2}
    assert details["scan_started_at"] and details["import_completed_at"]
    history = await api(f"/{j}/events?limit=200", key="read")
    assert history["total"] == sum(details["event_counts"].values())
    assert {"import_execution_started", "import_completed"} <= {
        e["event"] for e in history["items"]
    }
    placed = [event for event in history["items"] if event["event"] == "import_file_placed"]
    files = (await api(f"/{j}/files", key="read"))["items"]
    for file in files:
        detail = await api(f"/{j}/files/{file['id']}", key="read")
        assert detail["file"] == file
        assert detail["registration"]["storage_mode"] == ("referenced" if in_place else "managed")
        assert detail["registration"]["status"] == "completed"
        assert detail["metadata_write"] == (None if in_place else "pending")
    assert {event["file_id"] for event in placed} == {file["id"] for file in files}
    async with sec_db.begin() as s:
        s.add(
            ImportJobLog(
                import_job_id=j,
                level="INFO",
                event="import_file_placed",
                data={
                    "library_file_id": files[0]["library_file_id"],
                    "issue_id": files[1]["matched_issue_id"],
                },
            )
        )
    late = await api(f"/{j}/events?after_id={history['items'][-1]['id']}", key="read")
    assert late["total"] == 1 and late["items"][0]["file_id"] is None
    assert all(path.read_bytes() == data for path, data in originals.items())


async def test_activity_selects_worker_jobs_not_review_and_labels_failure(api, sec_db):
    await seed(sec_db)
    assert await api("/activity", key="read") == {"state": "idle", "job": None, "queued_count": 0}
    old, *_ = await seed(sec_db, completed=True)
    recent, *_ = await seed(sec_db, completed=True)
    async with sec_db.begin() as s:
        (await s.get(ImportJob, old)).status = ImportJobStatus.FAILED
        archived = await s.get(ImportJob, recent)
        archived.status = ImportJobStatus.FAILED
        archived.archived_at = datetime.now(UTC)
    fallback = await api("/activity")
    assert fallback["state"] == "failed" and fallback["job"]["id"] == old
    active, group, file = await seed(sec_db)
    queued, *_ = await seed(sec_db)
    async with sec_db.begin() as s:
        (await s.get(ImportJob, queued)).status = ImportJobStatus.PENDING
        job = await s.get(ImportJob, active)
        job.status = ImportJobStatus.IMPORTING
        job.import_started_at = datetime.now(UTC)
        job.progress_revision = 12
        job.progress_snapshot = {
            "phase": "importing",
            "mode": "import",
            "progress": 23,
            "message": "secret-data",
            "current_series_id": group,
            "current_file_id": file,
            "current_item_detail": "/incoming",
            "current_file_name": "secret-data",
            "current_file_progress_pct": 34,
            "elapsed_seconds": 4,
            "estimated_seconds_remaining": 16,
            "total_files_failed": 999,
        }
    info = await api("/activity", key="read")
    assert info["state"] == "active" and info["queued_count"] == 1
    assert info["job"] == await api(f"/{active}", key="read")
    activity = await api(f"/{active}/activity", key="read")
    assert activity["job"] == info["job"]
    assert activity["job"]["file_counts"] == {"matched": 1}
    assert activity["phase"] == "importing" and activity["import_started_at"]
    assert activity["series_id"] == group and activity["file_id"] == file
    assert activity["file_progress"] == 34
    assert activity["elapsed_seconds"] == 4 and activity["estimated_seconds_remaining"] == 16


async def test_archived_activity_and_events_not_raw_logs(api, sec_db):
    job, group, file = await seed(sec_db, completed=True)
    other, foreign_group, foreign_file = await seed(sec_db)
    now = datetime.now(UTC)
    async with sec_db.begin() as s:
        row = await s.get(ImportJob, job)
        row.archived_at = now
        row.progress_snapshot = {
            "phase": "secret-data",
            "current_series_id": foreign_group,
            "current_file_id": foreign_file,
            "current_file_progress_pct": 101,
            "elapsed_seconds": True,
            "estimated_seconds_remaining": -4,
        }
        for jid, level, event, data in (
            (job, "INFO", "import_completed", {}),
            (other, "ERROR", "import_scan_failed", {}),
            (job, "WARNING", "import_file_metadata_conflict", {"imported_file_id": file}),
            (
                job,
                "ERROR",
                "import_file_failed",
                {"imported_file_id": foreign_file, "imported_series_id": foreign_group},
            ),
            (job, "CUSTOM", "secret-data", {"imported_file_id": True}),
        ):
            s.add(
                ImportJobLog(
                    import_job_id=jid,
                    logged_at=now,
                    level=level,
                    event=event,
                    message="/incoming/secret-data",
                    data={**data, "error": "secret-data", "actor": "private-source"},
                )
            )
    details = await api(f"/{job}/activity")
    assert details["job"]["archived_at"]
    for field in (
        "phase",
        "series_id",
        "file_id",
        "file_progress",
        "elapsed_seconds",
        "estimated_seconds_remaining",
    ):
        assert details[field] is None
    assert details["event_counts"] == {"info": 1, "warning": 1, "error": 1, "other": 1}
    url = f"/{job}/events"
    page = await api(url + "?limit=2", key="read")
    assert page["total"] == 4 and page["has_more"]
    first, second = page["items"]
    assert first["event"] == "import_completed" and first["id"] < second["id"]
    assert second["level"] == "warning" and second["event"] == "import_file_metadata_conflict"
    assert second["file_id"] == file and second["series_id"] == group
    last = await api(url + f"?after_id={second['id']}")
    assert last["total"] == 2 and not last["has_more"]
    failure, unknown = last["items"]
    assert (
        failure["level"] == "error" and failure["file_id"] is None and failure["series_id"] is None
    )
    assert (
        unknown["event"] == "other" and unknown["level"] == "other" and unknown["file_id"] is None
    )
    assert (await api(url + "?min_level=warning"))["items"] == [second, failure]
    assert (await api(url + "?offset=2"))["items"] == last["items"]
    assert (await api(url + f"?after_id={unknown['id']}"))["total"] == 0
    async with sec_db() as s:
        assert (await s.get(ImportJob, job)).archived_at == now
        assert len(list(await s.scalars(select(ImportJobLog)))) == 5


@pytest.mark.parametrize("status", ["pending", "complete", "failed", "superseded", "secret-data"])
async def test_file_outcome_keeps_metadata_separate_and_limits_registration(api, sec_db, status):
    job, group, file = await seed(sec_db, completed=True)
    other, *_ = await seed(sec_db)
    async with sec_db.begin() as s:
        record = await s.get(ImportedFile, file)
        record.diagnostics = {"comicinfo_enrichment": {"status": status, "error": "secret-data"}}
        record.error_message = "secret-data"
        for jid in (job, other):
            s.add(
                ImportJobAction(
                    import_job_id=jid,
                    sequence_no=1,
                    phase="import",
                    action_type="library_file_registered",
                    status=ImportJobActionStatus.ROLLED_BACK,
                    payload={
                        "imported_file_id": file,
                        "library_file_id": 999,
                        "destination_path": "/incoming",
                        "converted": True,
                        "transfer_method": "copy",
                        "storage_mode": "managed",
                        "embedded_comicinfo_updated": False,
                        "original_source_path": "secret-data",
                    },
                )
            )
    outcome = await api(f"/{job}/files/{file}", key="read")
    assert outcome["file"] == (await api(f"/{job}/files"))["items"][0]
    assert outcome["file"]["issue_number_text"] == "50-X"
    assert outcome["file"]["series_id"] == group and outcome["file"]["status"] == "imported"
    assert outcome["file"]["library_file_id"] is None
    assert outcome["metadata_write"] == (status if status != "secret-data" else "unknown")
    assert outcome["follow_up_reasons"] == (["metadata_write"] if status == "failed" else [])
    assert outcome["registration"] == {
        "status": "rolled_back",
        "storage_mode": "managed",
        "transfer_method": "copy",
        "converted": True,
        "embedded_comicinfo_updated": False,
    }
    await api(f"/{other}/files/{file}", status=404)


async def test_file_outcome_omits_ambiguous_or_unsafe_journal_values(api, sec_db):
    job, _, file = await seed(sec_db, completed=True)
    url = f"/{job}/files/{file}"
    for seq in (1, 2):
        async with sec_db.begin() as s:
            s.add(
                ImportJobAction(
                    import_job_id=job,
                    sequence_no=seq,
                    phase="import",
                    action_type="library_file_registered",
                    payload={
                        "imported_file_id": file,
                        "transfer_method": "secret-data",
                        "storage_mode": "/incoming",
                        "converted": "true",
                        "embedded_comicinfo_updated": 1,
                    },
                )
            )
        registration = (await api(url))["registration"]
        if seq == 1:
            assert registration == {
                "status": "completed",
                "converted": None,
                "transfer_method": None,
                "storage_mode": None,
                "embedded_comicinfo_updated": None,
            }
        else:
            assert registration is None


async def test_file_outcomes_missing_legacy_evidence_and_scope(api, sec_db):
    j, _, file = await seed(sec_db, completed=True, unmatched=True)
    detail = await api(f"/{j}/files/{file}")
    assert detail["registration"] is None and detail["metadata_write"] is None
    assert detail["follow_up_reasons"] == ["no_match"]
    for path in ("/activity", f"/{j}/activity", f"/{j}/events", f"/{j}/files/{file}"):
        await api(path, key="write", status=403)
    for path in ("/99999/activity", "/99999/events", f"/{j}/files/99999"):
        await api(path, status=404)
    for args in ("limit=201", "offset=-1", "after_id=-1", "min_level=secret-data", "raw=true"):
        await api(f"/{j}/events?{args}", status=422)

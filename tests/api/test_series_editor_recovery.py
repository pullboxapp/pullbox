"""Sidecar retries retain their exact scope and never reapply library corrections."""

import json
from datetime import UTC, datetime

import pytest

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import FileFormat
from pullbox.services import series_sidecar
from pullbox.services.series_metadata_editor import read_editor_plan
from pullbox.utilities.models import UtilityJob
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_editor import (
    approve,
    endpoint,
)
from tests.api.test_series_metadata_editor import (
    metadata_queue as _metadata_queue,
)
from tests.api.test_series_metadata_editor import (
    sec_db as _sec_db,
)
from tests.api.test_series_metadata_editor import (
    sidecar_target as _sidecar_target,
)

pytest_plugins = ["conftest_security"]
metadata_queue = _metadata_queue
sec_db = _sec_db
sidecar_target = _sidecar_target


async def retry(client, series_id, job_id):
    response = await client.post(
        endpoint(series_id) + "/retry", json={"job_id": job_id}, headers=csrf(client)
    )
    assert response.status_code == 202, response.text
    return response.json()


async def test_retry_receipts_are_settled_distinct_and_from_the_review(
    authenticated_client, sidecar_target, metadata_queue, sec_db
):
    series_id, folder, _ = sidecar_target
    receipt = await approve(
        authenticated_client,
        series_id,
        {"edits": {"title": {"action": "set", "value": "Reviewed"}}},
    )
    async with sec_db() as session:
        job = await session.get(UtilityJob, receipt["job_id"])
        config = json.loads(job.config)
    plan = config["series_editor"]
    plan.pop("previous_results", None)
    assert (
        read_editor_plan(config).previous_results == ()
    )  # Previously queued jobs have no receipts.
    prior = {"directory": str(folder), "state": "COMPLETED", "reason": None}
    plan["previous_results"] = [prior]
    with pytest.raises(ValueError):
        read_editor_plan(config)  # A reported folder cannot also be writable.
    plan["targets"] = []
    assert read_editor_plan(config).previous_results == (prior,)
    for invalid in ({"state": "FAILED"}, {"directory": str(folder.parent / "Not reviewed")}):
        plan["previous_results"] = [{**prior, **invalid}]
        with pytest.raises(ValueError):
            read_editor_plan(config)


async def test_split_folder_retry_does_not_rewrite_completed_targets(
    authenticated_client, sidecar_target, sec_db, metadata_queue, monkeypatch
):
    series_id, folder, root = sidecar_target
    second = root / "Second"
    second.mkdir()
    comic = second / "Issue 002.cbz"
    comic.write_bytes(b"Original comic unchanged")
    async with sec_db.begin() as session:
        series = await session.get(Series, series_id)
        issue = Issue(series_id=series_id, issue_number=2)
        session.add(issue)
        await session.flush()
        session.add(
            LibraryFile(
                issue_id=issue.id,
                library_root_id=series.library_root_id,
                file_path=str(comic),
                file_name=comic.name,
                file_size=comic.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
            )
        )
    original = series_sidecar._publish

    failures = 0

    def failure(target, descriptor, stage):
        nonlocal failures
        if target.location.directory == str(second) and failures < 2:
            failures += 1
            raise OSError("Simulated unavailable storage")
        return original(target, descriptor, stage)

    monkeypatch.setattr(series_sidecar, "_publish", failure)
    receipt = await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"title": {"action": "set", "value": "Reviewed title"}},
        },
    )
    await metadata_queue.dispatch_next()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["library_saved"] and report["partial"] and report["retryable"], report
    assert {target["state"] for target in report["targets"]} == {"COMPLETED", "FAILED"}
    completed = (folder / "series.json").read_bytes(), (folder / "series.json").stat()
    first_retry = await retry(authenticated_client, series_id, receipt["job_id"])
    await metadata_queue.dispatch_next()
    again = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert again["retryable"] and {row["directory"] for row in again["targets"]} == {
        str(folder),
        str(second),
    }
    await retry(authenticated_client, series_id, first_retry["job_id"])
    await metadata_queue.dispatch_next()
    final = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert not final["partial"] and not final["retryable"], final
    assert final["job"]["state"] == "COMPLETED"
    assert [(t["directory"], t["state"]) for t in final["targets"]] == [
        (str(folder), "COMPLETED"),
        (str(second), "COMPLETED"),
    ]
    assert ((folder / "series.json").read_bytes(), (folder / "series.json").stat()) == completed
    assert (second / "series.json").exists()
    assert comic.read_bytes() == b"Original comic unchanged"


async def test_lost_publication_receipt_replays_without_rewriting(
    authenticated_client, sidecar_target, metadata_queue, monkeypatch
):
    series_id, folder, _ = sidecar_target
    original = series_sidecar._publish

    def lost_receipt(target, descriptor, stage):
        original(target, descriptor, stage)
        raise OSError("Simulated lost publication acknowledgement")

    monkeypatch.setattr(series_sidecar, "_publish", lost_receipt)
    receipt = await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"description": {"action": "set", "value": "Reviewed summary"}},
        },
    )
    await metadata_queue.dispatch_next()
    sidecar = folder / "series.json"
    published = sidecar.read_bytes(), sidecar.stat()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["partial"] and report["retryable"], report
    monkeypatch.setattr(series_sidecar, "_publish", original)
    await retry(authenticated_client, series_id, receipt["job_id"])
    await metadata_queue.dispatch_next()
    final = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert final["job"]["state"] == "COMPLETED", final
    assert (sidecar.read_bytes(), sidecar.stat()) == published


async def test_cancelled_queued_sidecar_retains_saved_library_and_can_retry(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    receipt = await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"title": {"action": "set", "value": "Saved before cancellation"}},
        },
    )
    async with sec_db() as session:
        await metadata_queue.cancel_job(session, receipt["job_id"])
        await session.commit()
        assert (await session.get(Series, series_id)).title == "Saved before cancellation"
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["job"]["state"] == "CANCELLED", report
    assert report["library_saved"] and report["retryable"], report
    assert not (folder / "series.json").exists()
    await retry(authenticated_client, series_id, receipt["job_id"])
    await metadata_queue.dispatch_next()
    assert (folder / "series.json").exists()

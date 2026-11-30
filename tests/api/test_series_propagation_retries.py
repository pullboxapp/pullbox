"""Mixed propagation writes retain paginated, read-only results across retries."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import update

from pullbox.services.series_metadata_propagation import KEY, approved_plan, job_details, read_plan
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.api.test_issue_archive_metadata import sec_db as sec_db


def write_config(size):
    return {
        KEY: {
            "series_id": 9,
            "mode": "write",
            "fields": ["publisher"],
            "series_key": "b" * 64,
            "targets": [
                {
                    "issue_id": n,
                    "label": f"Issue {n}",
                    "operation_id": uuid4().hex,
                    "review_key": "a" * 64,
                }
                for n in range(1, size + 1)
            ],
        }
    }


async def record(session, config, outcomes):
    job = UtilityJob(
        id=uuid4().hex,
        job_type=JobType.FILE_METADATA,
        display_name="Test write",
        state=JobState.COMPLETED,
        config=json.dumps(config),
    )
    session.add(job)
    await session.flush()
    for index, outcome in enumerate(outcomes):
        session.add(
            UtilityJobItem(
                id=uuid4().hex,
                job_id=job.id,
                item_index=index,
                operation="series_propagation",
                before_state=json.dumps({"target_index": index}),
                state=ItemState.COMPLETED if outcome else ItemState.FAILED,
                after_state=json.dumps({"outcome": outcome} if outcome else {}),
                error_message=None if outcome else "Retry this file",
            )
        )
    await session.flush()
    return job


async def test_repeated_retries_keep_every_selected_issue_on_exactly_one_results_page(sec_db):
    config = write_config(23)
    async with sec_db.begin() as session:
        # A pre-upgrade write plan does not contain previous_results.
        original = await record(session, config, ["written"] * 20 + ["current", None, None])
        retry = await approved_plan(session, 9, original.id, None, retry=True)
        assert [t.issue_id for t in retry.targets] == [22, 23]
        job = await record(session, {KEY: retry.model_dump(mode="json")}, ["written", None])
        retry = await approved_plan(session, 9, job.id, None, retry=True)
        retry_config = {KEY: retry.model_dump(mode="json")}
        assert retry_config[KEY]["targets"] == config[KEY]["targets"][-1:]
        assert len(await FileMetadataExecutor().generate_items(retry_config)) == 1
        final = await record(session, retry_config, ["written"])
        pages = [await job_details(session, final, page) for page in (1, 2, 3)]
        assert all(p["pages"] == 2 and not p["retryable"] and not p["ready_ids"] for p in pages)
        assert all(p["counts"] == {"current": 1, "written": 22} for p in pages)
        assert [len(p["targets"]) for p in pages] == [20, 3, 0]
        assert sorted(t["issue_id"] for p in pages for t in p["targets"]) == list(range(1, 24))
        with pytest.raises(ValueError, match="No unfinished eligible files"):
            await approved_plan(session, 9, final.id, None, retry=True)


@pytest.mark.parametrize("invalid", ["duplicate", "ready", "preview", "authority", "limit"])
def test_prior_results_must_be_settled_distinct_bounded_and_report_only(invalid):
    config = write_config(1)
    receipt = {"issue_id": 2, "label": "Issue 2", "outcome": "written"}
    config[KEY]["previous_results"] = [receipt]
    if invalid == "duplicate":
        receipt["issue_id"] = 1
    elif invalid == "ready":
        receipt["outcome"] = "ready"
    elif invalid == "preview":
        config[KEY]["mode"] = "preview"
        config[KEY]["targets"][0]["review_key"] = None
    elif invalid == "authority":
        receipt["operation_id"] = uuid4().hex
    else:
        config[KEY]["previous_results"] = [dict(receipt, issue_id=n) for n in range(2, 10002)]
    with pytest.raises(ValueError):
        read_plan(config)


async def test_unconfirmed_prior_outcome_requests_new_preview_instead_of_replaying(sec_db):
    config = write_config(2)
    async with sec_db.begin() as session:
        job = await record(session, config, ["written", None])
        await session.execute(
            update(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, UtilityJobItem.item_index == 0)
            .values(after_state="{}")
        )
        with pytest.raises(ValueError, match="Preview comic files again"):
            await approved_plan(session, 9, job.id, None, retry=True)


async def test_unverified_file_blocks_old_batch_retry_without_blaming_siblings(sec_db):
    async with sec_db.begin() as session:
        job = await record(session, write_config(3), ["written", None, None])
        job.state = JobState.FAILED
        job.error_message = "Could not verify the file"
        await session.execute(
            update(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, UtilityJobItem.item_index == 1)
            .values(after_state='{"outcome":"publication_review"}', error_message=job.error_message)
        )
        await session.execute(
            update(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, UtilityJobItem.item_index == 2)
            .values(state=ItemState.IN_PROGRESS, error_message=None)
        )
        report = await job_details(session, job, 1)
        assert not report["retryable"]
        assert report["counts"] == {"written": 1, "attention": 1, "unfinished": 1}
        assert [r["reason"] for r in report["targets"]] == ["", job.error_message, ""]
        with pytest.raises(ValueError, match="Preview comic files"):
            await approved_plan(session, 9, job.id, None, retry=True)


@pytest.mark.parametrize("mode", ["write", "preview"])
async def test_cancel_before_dispatch_lists_the_scope_but_only_retries_approved_writes(
    sec_db, mode
):
    manager = JobQueueManager(sec_db)
    config = write_config(21)
    config[KEY]["mode"] = mode
    if mode == "preview":
        for target in config[KEY]["targets"]:
            target["review_key"] = None
    else:
        config[KEY]["previous_results"] = [
            {"issue_id": 22, "label": "Issue 22", "outcome": "written"}
        ]
    async with sec_db.begin() as session:
        job = await manager.create_job(session, JobType.FILE_METADATA, "Test cancel", config)
        assert not (await job_details(session, job, 1))["retryable"]
        await manager.cancel_job(session, job.id)
    async with sec_db() as session:
        job = await session.get(UtilityJob, job.id)
        first, second = [await job_details(session, job, page) for page in (1, 2)]
        assert first["counts"] == (
            {"cancelled": 21, "written": 1} if mode == "write" else {"cancelled": 21}
        )
        assert first["pages"] == second["pages"] == 2
        rows = first["targets"] + second["targets"]
        assert [r["issue_id"] for r in rows if r["outcome"] == "cancelled"] == list(range(1, 22))
        assert not first["ready_ids"] and not second["ready_ids"]
        assert first["retryable"] == (mode == "write")
        if mode == "write":
            retry = await approved_plan(session, 9, job.id, None, retry=True)
            assert retry.model_dump(mode="json") == read_plan(config).model_dump(mode="json")
        else:
            with pytest.raises(ValueError):
                await approved_plan(session, 9, job.id, None, retry=True)
            with pytest.raises(ValueError):
                await approved_plan(session, 9, job.id, [1])


async def test_cancellation_with_worker_evidence_does_not_reconstruct_missing_items(sec_db):
    manager = JobQueueManager(sec_db)
    async with sec_db.begin() as session:
        job = await manager.create_job(
            session, JobType.FILE_METADATA, "Test cancel", write_config(2)
        )
        await manager.cancel_job(session, job.id)
        job.started_at = job.completed_at
        assert not (await job_details(session, job, 1))["retryable"]
        with pytest.raises(ValueError, match="No unfinished"):
            await approved_plan(session, 9, job.id, None, retry=True)


async def test_cancelled_job_preserves_finished_results_and_labels_pending_items_cancelled(sec_db):
    config = write_config(2)
    async with sec_db.begin() as session:
        job = await record(session, config, ["written", None])
        job.state = JobState.CANCELLED
        await session.execute(
            update(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, UtilityJobItem.item_index == 1)
            .values(state=ItemState.PENDING, error_message=None)
        )
        report = await job_details(session, job, 1)
        assert report["counts"] == {"written": 1, "cancelled": 1}
        assert report["retryable"]
        retry = await approved_plan(session, 9, job.id, None, retry=True)
        assert [item.issue_id for item in retry.targets] == [2]
        assert [row.issue_id for row in retry.previous_results] == [1]

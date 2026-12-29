"""Re-evaluate changed cover sources without changing the queued target or consent."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
import structlog
from sqlalchemy import select

from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services import cover_sources
from pullbox.services.cover_sources import Choice
from pullbox.services.library_artwork import CoverQueue, _work
from pullbox.services.locg_budget import ArtworkDeferredError
from pullbox.utilities.models import UtilityJob, UtilityJobLog
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_artwork import library as library

LOCG = Choice("locg", "7938850", "178013")
METRON = Choice("metron_api", "https://static.metron.cloud/image.jpg?private=not-for-logs")
CV = Choice("comicvine_api", "https://comicvine.gamespot.com/image.jpg")
GCD = Choice("gcd_api_v2", "606", "505")


@pytest.fixture
def repair(library, monkeypatch):
    factory, sid, iid, folder = library
    (folder / "series.jpg").write_bytes(jpeg())
    fetch = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(cover_sources, "fetch", fetch)
    return CoverQueue(factory, AsyncMock()), sid, iid, folder, fetch


async def logs(worker, run):
    async with worker.factory() as db:
        messages = await db.scalars(
            select(UtilityJobLog.message).where(UtilityJobLog.job_id == run)
        )
        return " ".join(messages).lower()


async def add_gcd(worker, sid, iid):
    async with worker.factory.begin() as db:
        for row in (
            SeriesExternalIdentity(series_id=sid, external_id="505"),
            IssueExternalIdentity(issue_id=iid, external_id="606"),
        ):
            row.identity_namespace = "gcd"
            row.verification_state = "verified"
            row.evidence_kind = "provider_result"
            db.add(row)


async def test_expired_fallback_after_restart_keeps_one_job(repair, monkeypatch):
    worker, sid, iid, folder, fetch = repair
    async with worker.factory.begin() as db:
        for row in (
            SeriesExternalIdentity(series_id=sid, external_id="123"),
            IssueExternalIdentity(issue_id=iid, external_id="456"),
        ):
            row.identity_namespace = "metron"
            row.verification_state = "verified"
            row.evidence_kind = "provider_result"
            db.add(row)
    cached = {("metron", "456", "123"): [METRON]}
    monkeypatch.setattr(
        cover_sources,
        "ordered",
        lambda choices, policies: tuple(sorted(choices, key=lambda c: c != LOCG)),
    )
    monkeypatch.setattr(cover_sources, "_cached_urls", AsyncMock(return_value=cached))
    with structlog.contextvars.bound_contextvars(request_id="repair-request"):
        assert await worker.queue_added(sid) == 1
    before = await worker.status(sid)
    assert "not-for-logs" not in str(before)
    cached.clear()
    worker = CoverQueue(worker.factory, worker.locg)
    await worker.drain()
    after = await worker.status(sid)
    assert after["saved"] == 1 and not after["skipped"]
    assert before["job_id"] == after["job_id"] and after["total"] == 1
    assert (folder / "issue_001.jpg").read_bytes() == jpeg()
    fetch.assert_awaited_once_with(worker.factory, worker.locg, LOCG, iid)
    text = await logs(worker, after["job_id"])
    assert "replan 1 of 3" in text and "from locg, metron to locg" in text
    assert "not-for-logs" not in text
    async with worker.factory() as db:
        rows = await db.scalars(
            select(UtilityJobLog.extra).filter_by(job_id=after["job_id"]).order_by(UtilityJobLog.id)
        )
        fields = [json.loads(raw or "{}") for raw in rows]
        assert {r.get("correlation_id") for r in fields} == {"repair-request"}
        assert any(r.get("event") == "artwork_repair_decision" for r in fields)
        assert fields[-1]["outcome"] == "completed"


@pytest.mark.parametrize("manual", [False, True])
async def test_new_verified_source_only_expands_automatic_work(repair, monkeypatch, manual):
    worker, sid, iid, _, fetch = repair
    monkeypatch.setattr(
        cover_sources, "get_settings", lambda: Mock(metadata_gcd_api_v2_enabled=True)
    )
    monkeypatch.setattr(
        cover_sources,
        "ordered",
        lambda choices, policies: tuple(sorted(choices, key=lambda c: c != GCD)),
    )
    if manual:
        await worker.enqueue(await worker.preview(sid))
    else:
        await worker.queue_added(sid)
    await add_gcd(worker, sid, iid)
    await worker.queue_added(sid)
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 1
    fetch.assert_awaited_once_with(worker.factory, worker.locg, LOCG if manual else GCD, iid)


async def test_priority_changed_during_download_discards_outdated_image(repair, monkeypatch):
    worker, sid, _, folder, fetch = repair
    options = [METRON, CV]
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: tuple(options))
    await worker.queue_added(sid)

    async def download(factory, locg, choice, issue):
        if choice == METRON:
            options.reverse()
            return jpeg((600, 900))
        return jpeg()

    fetch.side_effect = download
    await worker.drain()
    assert [call.args[2] for call in fetch.await_args_list] == [METRON, CV]
    assert (folder / "issue_001.jpg").read_bytes() == jpeg()
    assert (await worker.status(sid))["saved"] == 1


async def test_three_replans_are_per_cover_across_restarts_and_waits(repair, monkeypatch):
    worker, sid, _, folder, fetch = repair
    options = [METRON, CV]
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: (options[0],))
    await worker.queue_added(sid)
    run = (await worker.status(sid))["job_id"]
    fetch.side_effect = ArtworkDeferredError("cooldown", datetime.now(UTC) + timedelta(minutes=5))
    for _ in range(3):
        options.reverse()
        worker = CoverQueue(worker.factory, worker.locg)
        await worker.drain()
        assert (await worker.status(sid))["pending"] == 1
    fetch.side_effect = None
    options.reverse()
    await worker.drain()
    status = await worker.status(sid)
    assert status["skipped"] == 1 and not status["pending"]
    assert [call.args[2] for call in fetch.await_args_list] == [CV, METRON, CV]
    assert not (folder / "issue_001.jpg").exists()
    text = await logs(worker, run)
    assert "limit" in text and "not-for-logs" not in text


async def test_manual_rebuild_can_use_remaining_approved_fallback(repair, monkeypatch):
    worker, sid, _, _, fetch = repair
    options = [METRON, CV, LOCG]
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: tuple(options))
    await worker.enqueue(await worker.preview(sid))
    options[:] = [GCD, CV, LOCG]
    fetch.side_effect = [None, jpeg()]
    await worker.drain()
    assert [call.args[2] for call in fetch.await_args_list] == [CV, LOCG]
    assert (await worker.status(sid))["saved"] == 1


async def test_churning_series_cover_does_not_spend_the_issue_budget(repair, monkeypatch):
    worker, sid, iid, folder, fetch = repair
    (folder / "series.jpg").unlink()
    options = [CV, METRON]
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: tuple(options))
    assert await worker.queue_added(sid) == 2

    async def change_while_fetching(factory, locg, choice, issue):
        if not issue or fetch.await_count == 5:
            options.reverse()
        return jpeg()

    fetch.side_effect = change_while_fetching
    await worker.drain()
    status = await worker.status(sid)
    assert status["failures"] == [0] and status["saved"] == 1
    assert "limit" in status["skip_reasons"]["0"]
    assert [call.args[3] for call in fetch.await_args_list] == [0, 0, 0, 0, iid, iid]
    assert not (folder / "series.jpg").exists()
    assert (folder / "issue_001.jpg").read_bytes() == jpeg()


async def test_no_source_is_a_specific_skip_not_a_provider_retry(repair, monkeypatch):
    worker, sid, iid, _, fetch = repair
    await worker.queue_added(sid)
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: ())
    await worker.drain()
    fetch.assert_not_awaited()
    status = await worker.status(sid)
    assert "No eligible artwork source" in status["skip_reasons"][str(iid)]
    assert "replan" not in await logs(worker, status["job_id"])


async def test_added_source_rechecks_only_affected_work_during_hold(repair, monkeypatch):
    worker, sid, iid, _, fetch = repair
    monkeypatch.setattr(
        cover_sources, "get_settings", lambda: Mock(metadata_gcd_api_v2_enabled=True)
    )
    monkeypatch.setattr(cover_sources, "ordered", lambda choices, policies: tuple(choices))
    await worker.queue_added(sid)
    hold = ArtworkDeferredError("access")
    await worker.drain(hold)
    assert (await worker.status(sid))["waiting"] == 1
    await add_gcd(worker, sid, iid)
    await worker.queue_added(sid)
    await worker.drain(hold)
    fetch.assert_awaited_once_with(worker.factory, worker.locg, GCD, iid)
    assert (await worker.status(sid))["saved"] == 1


@pytest.mark.parametrize("change", ["issue", "parent", "number", "custom", "file"])
async def test_changed_identity_or_destination_never_replans(repair, change):
    worker, sid, iid, folder, fetch = repair
    await worker.queue_added(sid)
    path = folder / "issue_001.jpg"
    async with worker.factory.begin() as db:
        if change == "issue":
            (await db.scalar(select(IssueExternalIdentity))).external_id = "900"
        elif change == "parent":
            (await db.scalar(select(SeriesExternalIdentity))).external_id = "901"
        elif change == "number":
            (await db.get(Issue, iid)).issue_number = 5
        elif change == "custom":
            (await db.get(Issue, iid)).cover_path = "custom.jpg"
        else:
            path.write_bytes(jpeg((440, 600)))
    await worker.drain()
    fetch.assert_not_awaited()
    status = await worker.status(sid)
    assert status["skipped"] == 1 and status["failures"] == [iid]
    if change == "file":
        assert path.read_bytes() == jpeg((440, 600))
    else:
        assert not path.exists()
    text = await logs(worker, status["job_id"])
    assert "issue" in text and ("changed" in text or "protected" in text)


async def test_already_repaired_is_not_a_warning_or_a_second_download(repair):
    worker, sid, iid, folder, fetch = repair
    await worker.queue_added(sid)
    (folder / "issue_001.jpg").write_bytes(jpeg())
    async with worker.factory.begin() as db:
        (await db.get(Issue, iid)).cover_path = f"/api/v1/issues/{iid}/cover"
    await worker.drain()
    fetch.assert_not_awaited()
    status = await worker.status(sid)
    assert status["skipped"] == status["saved"] == 0 and status["satisfied"] == 1
    async with worker.factory() as db:
        job = await db.get(UtilityJob, status["job_id"])
        assert job.completed_items == 1 and not job.warning_count
        assert "already" in job.sync_fields["status_message"]


async def test_legacy_mismatch_does_not_gain_new_sources(repair):
    worker, sid, iid, _, fetch = repair
    await worker.queue_added(sid)
    async with worker.factory.begin() as db:
        row = await db.scalar(_work(sid))
        row.payload = {key: value for key, value in row.payload.items() if key != "guards"}
        (await db.get(Issue, iid)).cover_url = CV.key
    await worker.drain()
    fetch.assert_not_awaited()
    status = await worker.status(sid)
    assert status["skipped"] == 1
    assert "preview" in await logs(worker, status["job_id"])

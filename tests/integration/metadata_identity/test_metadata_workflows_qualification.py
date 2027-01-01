"""Qualify the three independent metadata approvals against the same managed comic."""

from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services import enrichment_jobs as refresh
from pullbox.services import library_sync as sync
from pullbox.services import metadata_conflicts as reconcile
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_enrichment import EnrichmentCatalog, EnrichmentFields
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_library_sync import library, manager, preview, submit
from tests.integration.metadata_identity.test_metadata_conflicts import decide

pytestmark = pytest.mark.asyncio


async def cached_provider(factory, monkeypatch):
    source = MetadataSource.METRON_API
    async with factory.begin() as db:
        db.add(
            MetadataSourceConfig(
                source=source.value,
                priority=1,
                revision=3,
                enabled=True,
                credential_secret="unused",
            )
        )
    cache = MetadataReadCache(factory)
    parent = ProviderSeriesRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="12",
        title="Example",
        description="Cached series summary",
    )
    issue = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        series_external_id="12",
        issue_number_text="50-X",
        title="Cached title",
        description="Do not overwrite",
        page_count=48,
    )
    for capability, row in [
        (SourceCapability.SERIES_DETAILS, parent),
        (SourceCapability.ISSUE_DETAILS, issue),
    ]:
        await cache.get(
            source,
            3,
            capability,
            row.external_id,
            1,
            MetadataFetch[type(row)],
            AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=row)),
            lambda _: None,
            conditional=False,
        )

    def forbidden(*args, **kwargs):
        pytest.fail("These workflows may only use the evidence already on disk")

    monkeypatch.setattr(MetadataReadCache, "get", forbidden)
    monkeypatch.setattr("pullbox.providers.metadata.sources._metron", forbidden)
    monkeypatch.setattr("pullbox.services.metadata_sources.decrypt_secret", forbidden)


async def apply_refresh(factory, sid, *, selected=None):
    jobs = manager(factory)
    async with factory.begin() as db:
        job = await refresh.queue_preview(
            db,
            jobs,
            sid,
            41,
            "Operator",
            issue_ids=selected,
            fields=EnrichmentFields.parse("titles", mode="missing"),
            catalog=EnrichmentCatalog.LOCAL_CACHED,
        )
        run = job.id
    await jobs.dispatch_next()
    async with factory.begin() as db:
        job = await db.get(UtilityJob, run)
        assert job.state == JobState.COMPLETED
        view = await refresh.job_view(db, job, 1)
        assert view["preview_token"], view["records"]
        applied = await refresh.queue_apply(db, jobs, job, view["preview_token"], "Operator")
        result = applied.id
    await jobs.dispatch_next()
    async with factory() as db:
        applied = await db.get(UtilityJob, result)
        assert applied.state == JobState.COMPLETED and not applied.failed_items
        assert not await db.scalar(
            select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
        )
    return result


@pytest.mark.parametrize("decision", ["library", "ComicInfo.xml"])
async def test_refresh_then_reconcile_then_sync(identity_probe_db, tmp_path, monkeypatch, decision):
    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path, conflict=True)
    original = path.read_bytes()
    sidecar = path.parent / "series.json"
    await cached_provider(factory, monkeypatch)
    applied = await apply_refresh(factory, sid, selected=[iid])
    async with factory.begin() as db:
        issue = await db.get(Issue, iid)
        assert (issue.title, issue.description, issue.page_count) == (
            "Cached title",
            "Saved summary",
            None,
        )
        assert (await db.get(Series, sid)).description is None
        job = await reconcile.from_refresh(db, 41, "Operator", applied)
        review = job.id
    await manager(factory).dispatch_next()
    async with factory() as db:
        page = await reconcile.open_page(db, 41, review)
        rows = reconcile.receipts(page)
        assert [r["target"] for r in rows] == [iid]
        code = f"{iid}:issue.description:{decision}"
        assert code in rows[0]["choices"]
        decision_token = page.confirmation()
    await decide(factory, review, decision_token, [code])
    expected = "Saved summary" if decision == "library" else "File version"
    async with factory() as db:
        before = (await issue_editor_state(db, iid)).issues[0]
        assert before.values.description == expected
        assert (
            await db.scalar(
                select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
            )
        ) is None
    run, token, changes = await preview(factory, reconcile_run=review)
    assert set(changes) == {iid} and changes[iid]["ready"], changes
    with pytest.raises(ValueError):
        await submit(factory, run, decision_token, [str(iid)])
    assert path.read_bytes() == original and not sidecar.exists()
    write = await submit(factory, run, token, [str(iid)])
    assert path.read_bytes() == original
    await manager(factory).dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, write)).completed_items == 1
        after = (await issue_editor_state(db, iid)).issues[0]
        assert (
            after.baseline == before.baseline
            and after.baseline_revision == before.baseline_revision
        )
        assert after.values.description == expected and after.values.title == "Cached title"
    assert not sidecar.exists()
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            data = archive.read(name)
            assert expected.encode() in data and b"Cached title" in data
    _, _, repeat = await preview(factory, reconcile_run=review)
    assert repeat[iid]["current"] and not repeat[iid]["ready"]


async def test_refresh_series_and_issue_handoff_remain_independently_selectable(
    identity_probe_db, tmp_path, monkeypatch
):
    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path)
    original = path.read_bytes()
    await cached_provider(factory, monkeypatch)
    applied = await apply_refresh(factory, sid)
    run, token, rows = await preview(factory, refresh_run=applied)
    assert set(rows) == {-sid, iid} and all(r["ready"] for r in rows.values()), rows
    sidecar = path.parent / "series.json"
    assert not sidecar.exists() and path.read_bytes() == original
    await submit(factory, run, token, [str(-sid)])
    await manager(factory).dispatch_next()
    assert "Cached series summary" in sidecar.read_text()
    assert path.read_bytes() == original
    async with factory() as db:
        view = await sync.open_page(db, 41, run)
        results, live = await sync.results(db, view)
        states = {r["target"]: r for r in results}
        assert not live and states[-sid]["status"] == "Written"
        assert states[iid]["ready"] and not states[iid]["applied"]

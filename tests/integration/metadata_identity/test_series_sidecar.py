"""Saved canonical series output uses the existing SQLite/PostgreSQL admission guards."""

import asyncio
import json
import threading
from datetime import UTC, datetime

import pytest

from pullbox.models import Issue, LibraryFile, LibraryRoot, Series
from pullbox.models.config import SystemConfig
from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
from pullbox.models.library import FileFormat
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.services import series_sidecar


@pytest.fixture
async def managed_series(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    folder = tmp_path / "Series"
    folder.mkdir()
    comic = folder / "Issue 001.cbz"
    comic.write_bytes(b"Archive must remain untouched")
    async with factory.begin() as session:
        root = LibraryRoot(name="Managed", path=str(tmp_path))
        session.add(root)
        await session.flush()
        series = Series(
            title="Verified multi-provider series",
            sort_title="verified",
            comicvine_id=42,
            path=str(folder),
            library_root_id=root.id,
        )
        session.add(series)
        await session.flush()
        for namespace, external in (("comicvine", "42"), ("metron", "12"), ("gcd", "30")):
            session.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace=namespace,
                    external_id=external,
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        issue = Issue(series_id=series.id, issue_number=1)
        session.add(issue)
        await session.flush()
        session.add(
            LibraryFile(
                file_path=str(comic),
                file_name=comic.name,
                file_size=comic.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
                library_root_id=root.id,
                issue_id=issue.id,
            )
        )
        series_id, root_id = series.id, root.id
    return factory, series_id, root_id, folder, comic


async def prepare(factory, series_id):
    async with factory() as session:
        return await series_sidecar.prepare_series_sidecar(session, series_id)


async def write(factory, series_id, key):
    async with factory() as session:
        return await series_sidecar.write_series_sidecar(session, series_id, key)


async def test_refresh_reconciles_only_corroborated_cover_and_catalog_growth(managed_series):
    from datetime import timedelta

    from sqlalchemy import select

    from pullbox.core.metadata_identity import MetadataEntityKind as Kind
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.core.series_sidecar import render_series_sidecar
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.schemas.metadata_snapshot import (
        FieldOrigin,
        MetadataSnapshot,
        MetadataValues,
        field_domain,
    )
    from pullbox.schemas.metadata_sources import SourceCapability
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.services.metadata_read_cache import _KIND, _address

    factory, sid, _, folder, comic = managed_series
    series_file = folder / "series.json"
    now = datetime.now(UTC)
    old = "https://static.metron.cloud/media/covers/test.jpg"
    new = "https://comicvine.gamespot.com/covers/test.jpg"
    metron, cv = MetadataSource.METRON_API, MetadataSource.COMICVINE_API
    identities = (await prepare(factory, sid)).binding.snapshot.identities

    def snapshot(cover, count, source):
        return MetadataSnapshot(
            entity_kind=Kind.SERIES,
            identities=identities,
            values=MetadataValues(image_url=cover, issue_count=count),
            origins=(
                FieldOrigin(
                    field="image_url",
                    domain=field_domain(Kind.SERIES, "image_url"),
                    source=source,
                    observed_at=now,
                ),
                FieldOrigin(
                    field="issue_count",
                    domain=field_domain(Kind.SERIES, "issue_count"),
                    source=source if source == metron else None,
                    derivation=None if source == metron else "catalog",
                    observed_at=now,
                ),
            ),
        )

    def cached(source, external, **fields):
        capability = (
            SourceCapability.ISSUE_DETAILS
            if "series_external_id" in fields
            else SourceCapability.SERIES_DETAILS
        )
        key, request = _address(source, 1, capability, external, 1)
        return MetadataProviderCacheEntry(
            provider_name=source.value,
            cache_kind=_KIND,
            cache_key=key,
            request=request,
            fetched_at=now,
            expires_at=now + timedelta(days=1),
            payload={
                "status": "ok",
                "data": {
                    "source": source.value,
                    "identity_namespace": source.identity_namespace.value,
                    "external_id": external,
                    "title": "Test",
                    **fields,
                },
            },
        )

    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.cover_url, series.issue_count = new, 2
        first = await db.scalar(select(Issue).where(Issue.series_id == sid))
        other = Issue(series_id=sid, issue_number=2)
        db.add(other)
        await db.flush()
        for i, source in enumerate((metron, cv)):
            db.add(MetadataSourceConfig(source=source.value, enabled=True, priority=10 + i))
            db.add(
                IssueExternalIdentity(
                    issue_id=(first if i == 0 else other).id,
                    identity_namespace=source.identity_namespace.value,
                    external_id=str(71 + i),
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        db.add_all(
            [
                SystemConfig(key="series_sidecars_on_refresh", value="true", value_type="bool"),
                cached(cv, "42", image_url=new),
                cached(metron, "12", issue_count=1),
                cached(metron, "71", series_external_id="12", issue_number_text="1", image_url=old),
            ]
        )
        await db.flush()
        await save_metadata_baselines(db, [MetadataBaselineWrite(sid, snapshot(new, 2, cv), 0)])

    async def sync():
        async with factory() as db:
            return await series_sidecar.sync_refreshed_series_sidecars(db, sid)

    prior = json.loads(
        render_series_sidecar(snapshot(old, 1, metron), (), b'{"custom":"keep"}', updated_at=now)
    )
    for edit in ("url", "count", "other", "protected"):
        data = json.loads(json.dumps(prior))
        saved = data["pullbox"]["snapshot"]
        if edit == "url":
            saved["values"]["image_url"] = old.replace("test", "custom")
        elif edit == "count":
            data["metadata"] = {"issue_count": 9}
        elif edit == "other":
            saved["values"]["publisher"] = "My publisher"
        else:
            saved["origins"][0].update(source=None, user_override=True)
        previous = json.dumps(data).encode()
        series_file.write_bytes(previous)
        assert (await sync()).counts["blocked"] == 1
        assert series_file.read_bytes() == previous
    series_file.write_text(json.dumps(prior))
    assert (await sync()).counts["updated"] == 1
    data = json.loads(series_file.read_bytes())
    values = data["pullbox"]["snapshot"]["values"]
    assert values["image_url"] == new and values["issue_count"] == data["total_issues"] == 2
    assert data["custom"] == "keep" and comic.read_bytes() == b"Archive must remain untouched"
    assert (await sync()).counts["current"] == 1
    # Even the exact old provider URL is insufficient without current evidence.
    async with factory.begin() as db:
        key, _ = _address(metron, 1, SourceCapability.ISSUE_DETAILS, "71", 1)
        detail = await db.scalar(
            select(MetadataProviderCacheEntry).where(MetadataProviderCacheEntry.cache_key == key)
        )
        detail.expires_at = now
    cover_only = json.loads(json.dumps(data))
    current = cover_only["pullbox"]["snapshot"]
    current["values"]["image_url"] = old
    next(item for item in current["origins"] if item["field"] == "image_url")["source"] = (
        metron.value
    )
    unchanged = json.dumps(cover_only).encode()
    series_file.write_bytes(unchanged)
    assert (await sync()).counts["blocked"] == 1
    assert series_file.read_bytes() == unchanged


async def test_same_verified_provider_identities_and_no_archive_mutation(managed_series):
    import structlog

    factory, series_id, _, folder, comic = managed_series
    before = comic.read_bytes(), comic.stat()
    plan = await prepare(factory, series_id)
    with structlog.testing.capture_logs() as logs:
        result = await write(factory, series_id, plan.preview.review_key)
    [event] = [r for r in logs if r["event"] == "metadata_sidecar_sync"]
    assert event["updated"] == 1 and event["series_id"] == series_id and event["blocked"] == 0
    assert str(folder) not in str(event)
    assert result.written == 1
    data = json.loads((folder / "series.json").read_bytes())
    assert data["pullbox"]["snapshot"] == plan.preview.snapshot.model_dump(mode="json")
    assert {ref["namespace"] for ref in data["pullbox"]["snapshot"]["identities"]} == {
        "comicvine",
        "metron",
        "gcd",
    }
    assert set(data["pullbox"]["links"]) == {"comicvine", "metron", "gcd"}
    assert (comic.read_bytes(), comic.stat()) == before


@pytest.fixture
async def passive_release_volume(managed_series):
    from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
    from pullbox.core.metadata_identity import MetadataEntityKind as Kind
    from pullbox.schemas.metadata_snapshot import (
        FieldOrigin,
        MetadataSnapshot,
        MetadataValues,
        PassiveReleaseOrigin,
    )
    from pullbox.schemas.metadata_sources import MetadataDomain
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
    from pullbox.services.metadata_entity_values import apply_series_metadata_values

    factory, series_id, *_ = managed_series
    origin = PassiveReleaseOrigin(
        locg_series_id="77", release_ids=("1001", "1002"), fetched_at=datetime.now(UTC)
    )
    async with factory.begin() as session:
        series = await session.get(Series, series_id)
        session.add(
            SeriesExternalIdentity(
                series_id=series_id,
                identity_namespace="locg",
                external_id="77",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await session.flush()
        claims = (("comicvine", "42"), ("metron", "12"), ("gcd", "30"), ("locg", "77"))
        snapshot = MetadataSnapshot(
            entity_kind=Kind.SERIES,
            identities=tuple(
                ExternalIdentityRef(IdentityNamespace(namespace), Kind.SERIES, identifier)
                for namespace, identifier in claims
            ),
            values=MetadataValues(title=series.title, sort_title=series.sort_title, volume="2"),
            origins=(
                FieldOrigin(
                    field="volume",
                    domain=MetadataDomain.CORE,
                    observed_at=datetime.now(UTC),
                    passive_release=origin,
                ),
            ),
        )
        await apply_series_metadata_values(session, series, snapshot.values)
        await save_metadata_baselines(session, [MetadataBaselineWrite(series_id, snapshot, 0)])
    return origin


async def test_passive_release_provenance_reuses_existing_sidecar_without_archive_mutation(
    managed_series,
    passive_release_volume,
):
    factory, series_id, _, folder, comic = managed_series
    before = comic.read_bytes(), comic.stat()
    plan = await prepare(factory, series_id)
    result = await write(factory, series_id, plan.preview.review_key)
    assert result.written == 1
    data = json.loads((folder / "series.json").read_bytes())
    saved = data["pullbox"]["snapshot"]
    assert saved["values"]["volume"] == "2"
    provenance = next(item for item in saved["origins"] if item["field"] == "volume")
    assert provenance["passive_release"] == passive_release_volume.model_dump(mode="json")
    assert provenance["source"] is None
    assert provenance["user_override"] is False
    assert (comic.read_bytes(), comic.stat()) == before


@pytest.mark.usefixtures("passive_release_volume")
async def test_sidecar_preserves_intentional_volume_clear_over_passive_release(managed_series):
    factory, series_id, _, folder, comic = managed_series
    before = comic.read_bytes(), comic.stat()
    async with factory.begin() as session:
        series = await session.get(Series, series_id)
        assert series.volume == "2"
        # Leave the prior snapshot intact: it must not resurrect a cleared library value.
        series.volume = None

    plan = await prepare(factory, series_id)
    assert plan.preview.snapshot.values.volume is None
    result = await write(factory, series_id, plan.preview.review_key)
    assert result.written == 1
    saved = json.loads((folder / "series.json").read_bytes())["pullbox"]["snapshot"]
    assert saved["values"]["volume"] is None
    provenance = next(item for item in saved["origins"] if item["field"] == "volume")
    assert provenance["user_override"] is True
    assert provenance["passive_release"] is None
    assert provenance["source"] is None
    assert (comic.read_bytes(), comic.stat()) == before


async def test_active_import_blocks_sidecar_and_cleans_staging(managed_series):
    factory, series_id, _, folder, comic = managed_series
    plan = await prepare(factory, series_id)
    async with factory.begin() as session:
        session.add(
            ImportJob(
                source_path=str(folder),
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.IMPORTING,
            )
        )
    result = await write(factory, series_id, plan.preview.review_key)
    assert result.written == 0
    assert result.targets[0].action == "blocked"
    assert "import" in result.targets[0].reason.lower()
    assert not (folder / "series.json").exists()
    assert not list(folder.glob(".pullbox-series-*.tmp"))
    assert comic.read_bytes() == b"Archive must remain untouched"


async def test_opt_in_refresh_respects_import_guard_and_leaves_current_sidecar_untouched(
    managed_series,
):
    factory, series_id, _, folder, comic = managed_series
    sidecar = folder / "series.json"
    async with factory.begin() as session:
        session.add(SystemConfig(key="series_sidecars_on_refresh", value="true", value_type="bool"))
        job = ImportJob(
            source_path=str(folder),
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.IMPORTING,
        )
        session.add(job)
        await session.flush()
        job_id = job.id
    async with factory() as session:
        blocked = await series_sidecar.sync_refreshed_series_sidecars(session, series_id)
        assert blocked.outcome == "review"
        assert blocked.counts == {"updated": 0, "current": 0, "blocked": 1}
    assert not sidecar.exists()
    assert not list(folder.glob(".pullbox-series-*.tmp"))
    async with factory.begin() as session:
        (await session.get(ImportJob, job_id)).status = ImportJobStatus.COMPLETED
    async with factory() as session:
        updated = await series_sidecar.sync_refreshed_series_sidecars(session, series_id)
        assert updated.outcome == "updated"
        assert updated.counts == {"updated": 1, "current": 0, "blocked": 0}
        before = sidecar.stat()
        current = await series_sidecar.sync_refreshed_series_sidecars(session, series_id)
        assert current.outcome == "current"
        assert current.counts == {"updated": 0, "current": 1, "blocked": 0}
    after = sidecar.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert comic.read_bytes() == b"Archive must remain untouched"


async def test_changed_root_policy_invalidates_approval(managed_series):
    factory, series_id, root_id, folder, _ = managed_series
    plan = await prepare(factory, series_id)
    async with factory.begin() as session:
        (await session.get(LibraryRoot, root_id)).allow_managed_writes = False
    with pytest.raises(ValueError, match="changed after preview"):
        await write(factory, series_id, plan.preview.review_key)
    assert not (folder / "series.json").exists()
    assert not list(folder.glob(".pullbox-series-*.tmp"))


async def test_cancel_during_stage_joins_short_write_and_cleans_staging(
    managed_series, monkeypatch
):
    factory, series_id, _, folder, comic = managed_series
    plan = await prepare(factory, series_id)
    entered, release = threading.Event(), threading.Event()
    original_stage = series_sidecar._stage

    def blocked_stage(target):
        entered.set()
        assert release.wait(10), "Test must release sidecar worker"
        return original_stage(target)

    monkeypatch.setattr(series_sidecar, "_stage", blocked_stage)
    task = asyncio.create_task(write(factory, series_id, plan.preview.review_key))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(folder.glob(".pullbox-series-*.tmp"))
    assert json.loads((folder / "series.json").read_bytes())["comicid"] == 42
    assert comic.read_bytes() == b"Archive must remain untouched"

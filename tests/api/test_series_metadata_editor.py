"""Series corrections save canonical metadata without propagating into comics."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import FileFormat
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob, UtilityJobItem
from tests.api.test_issue_archive_metadata import sec_db as _sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_sidecar import sidecar_target as _sidecar_target

pytest_plugins = ["conftest_security"]
sec_db = _sec_db
sidecar_target = _sidecar_target


@pytest.fixture
def metadata_queue(sec_db, monkeypatch):
    import pullbox.api.v1.series_metadata_links as api

    manager = JobQueueManager(sec_db)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(api, "_get_manager", lambda: manager, raising=False)
    monkeypatch.setattr(api, "_schedule_dispatch", lambda manager: None, raising=False)
    return manager


def endpoint(series_id):
    return f"/api/v1/series/{series_id}/metadata-editor"


async def test_comparison_retains_last_success_but_never_fetches_api_on_open(
    authenticated_client, sidecar_target, monkeypatch, sec_db, metadata_queue
):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.models.metadata_identity import SeriesProviderObservation
    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderSeriesRead, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    series_id, folder, _ = sidecar_target
    url = endpoint(series_id) + "/sources"
    seen = []
    failure = False

    async def lookup(self, source, external_id):
        seen.append(source)
        if failure:
            return MetadataFetch(status=SourceStatus.RATE_LIMITED)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderSeriesRead(
                source=source,
                external_id=external_id,
                identity_namespace=source.identity_namespace,
                title="Local title" if source is MetadataSource.COMICVINE_LOCAL else "API title",
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "series", lookup)
    monkeypatch.setattr(MetadataSourceRegistry, "_unavailable", lambda *a, **kw: None)
    read = await authenticated_client.get(url)
    assert read.status_code == 200, read.text
    assert seen == [MetadataSource.COMICVINE_LOCAL]
    assert read.json()["sources"][0]["values"]["title"] == "Local title"
    fetched = await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    assert fetched.status_code == 200, fetched.text
    assert seen[-1] is MetadataSource.COMICVINE_API
    row = fetched.json()["sources"][0]
    assert row["values"] == {"title": "API title"} and row["checked_at"]
    seen.clear()
    reopened = (await authenticated_client.get(url)).json()
    assert seen == [MetadataSource.COMICVINE_LOCAL]
    assert row in reopened["sources"]
    failure = True
    retry = (
        await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    ).json()
    assert retry["sources"][0]["values"] == row["values"]
    assert retry["sources"][0]["status"] == "rate_limited"
    assert retry["sources"][0]["checked_at"] == row["checked_at"]
    async with sec_db() as session:
        assert (await session.get(Series, series_id)).title == "Test series"
        saved = (await session.scalars(select(SeriesProviderObservation))).one()
        assert saved.checked_at.isoformat() == row["checked_at"].replace("Z", "+00:00")
        original = saved.id, saved.created_at
        saved.updated_at = datetime(2000, 1, 1, tzinfo=UTC)
        await session.commit()
    failure = False
    refreshed = await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    assert refreshed.status_code == 200, refreshed.text
    async with sec_db() as session:
        updated = (await session.scalars(select(SeriesProviderObservation))).one()
        assert (updated.id, updated.created_at) == original
        assert updated.updated_at >= updated.created_at
    assert not (folder / "series.json").exists()
    await approve(
        authenticated_client,
        series_id,
        {
            "mode": "library_only",
            "edits": {
                "title": {
                    "action": "set",
                    "value": row["values"]["title"],
                    "selection": {"source": row["source"], "proof": row["proofs"]["title"]},
                }
            },
        },
    )
    report = await authenticated_client.post(
        endpoint(series_id) + "/preview",
        json={"mode": "library_only"},
        headers=csrf(authenticated_client),
    )
    field = next(f for f in report.json()["editor_fields"] if f["key"] == "series.title")
    assert field["current_source_label"] == "ComicVine API" and field["overridden"]


async def test_fetch_reuses_exact_detail_without_redating_or_calling_provider(
    authenticated_client, sidecar_target, monkeypatch, metadata_queue, sec_db
):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.models.metadata_identity import SeriesProviderObservation
    from pullbox.schemas.metadata_sources import ProviderSeriesRead
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_read_cache import MetadataReadCache

    checked = datetime(2026, 1, 1, tzinfo=UTC)

    async def warm(self, source, revision, external_id):
        return checked, ProviderSeriesRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id=external_id,
            title="Known exact match",
        )

    async def network(*args):
        pytest.fail("Fetch must reuse the exact fresh response")

    monkeypatch.setattr(MetadataSourceRegistry, "_unavailable", lambda *a, **kw: None)
    monkeypatch.setattr(MetadataReadCache, "peek_series", warm)
    monkeypatch.setattr(MetadataSourceRegistry, "series", network)
    url = endpoint(sidecar_target[0]) + "/sources"
    result = await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    assert result.status_code == 200
    row = next(r for r in result.json()["sources"] if r["source"] == MetadataSource.COMICVINE_API)
    assert row["values"]["title"] == "Known exact match"
    assert datetime.fromisoformat(row["checked_at"]) == checked
    async with sec_db() as session:
        saved = (await session.scalars(select(SeriesProviderObservation))).one()
        assert saved.checked_at == checked


@pytest.mark.parametrize("change", ["revision", "conflict", "compatible", "legacy"])
async def test_series_comparison_rechecks_link_evidence(
    authenticated_client, sidecar_target, monkeypatch, sec_db, metadata_queue, change
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
        MetadataSource,
    )
    from pullbox.models.metadata_identity import SeriesExternalIdentity, SeriesProviderObservation
    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderSeriesRead, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_read_cache import MetadataReadCache

    sid, folder, _ = sidecar_target
    client = authenticated_client
    url = endpoint(sid)
    calls = []

    def link(namespace, external_id):
        return SeriesExternalIdentity(
            series_id=sid,
            identity_namespace=namespace,
            external_id=external_id,
            verification_state="verified",
            evidence_kind="provider_result",
        )

    async with sec_db.begin() as session:
        session.add(link("metron", "101"))

    profile = ProviderSeriesRead(
        source=MetadataSource.METRON_API,
        external_id="101",
        identity_namespace=IdentityNamespace.METRON,
        title="Metron title",
        cross_identities=[
            ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.SERIES, "123")
        ],
        image_url="https://example.invalid/do-not-store",
    )

    async def lookup(self, source, external_id):
        if source != MetadataSource.METRON_API:
            return MetadataFetch(status=SourceStatus.UNAVAILABLE)
        calls.append(external_id)
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    def metron(response):
        assert response.status_code == 200, response.text
        return next(row for row in response.json()["sources"] if row["source"] == "metron_api")

    monkeypatch.setattr(MetadataSourceRegistry, "series", lookup)
    monkeypatch.setattr(MetadataSourceRegistry, "_unavailable", lambda *args, **kw: None)
    headers = csrf(client)
    initial = metron(await client.post(url + "/sources", json={}, headers=headers))
    assert initial["values"] == {"title": "Metron title"}
    body = {
        "mode": "library_only",
        "edits": {
            "title": {
                "action": "set",
                "value": "Metron title",
                "selection": {"source": initial["source"], "proof": initial["proofs"]["title"]},
            }
        },
    }
    preview = await client.post(url + "/preview", json=body, headers=headers)
    assert preview.status_code == 200 and preview.json()["ready"]
    async with sec_db.begin() as session:
        saved = (await session.scalars(select(SeriesProviderObservation))).one()
        assert "do-not-store" not in json.dumps(saved.values_json)
        if change == "revision":
            (await session.get(SeriesExternalIdentity, saved.identity_id)).revision += 1
        elif change == "legacy":
            saved.values_json = {"title": "Old unbound title"}
        else:
            session.add(link("gcd", "123" if change == "compatible" else "456"))

    if change in {"revision", "conflict"}:
        # Neither the original preview nor a new preview with the old tab's selection is valid.
        stale = await client.post(
            url + "/write",
            json={**body, "review_key": preview.json()["review_key"]},
            headers=headers,
        )
        assert stale.status_code == 409, stale.text
        stale = await client.post(url + "/preview", json=body, headers=headers)
        assert stale.status_code == 409, stale.text[:160]
    reopened = metron(await client.get(url + "/sources"))
    assert calls == ["101"]
    if change == "compatible":
        assert reopened["values"] == initial["values"]
        return
    assert not reopened["values"] and not reopened.get("proofs")

    async def warm(self, source, revision, external_id):
        if source == MetadataSource.METRON_API:
            return datetime.now(UTC), profile.model_copy(update={"cross_identities": []})
        return None

    monkeypatch.setattr(MetadataReadCache, "peek_series", warm)
    assert not metron(await client.get(url + "/sources"))["values"]
    assert calls == ["101"]
    checked = metron(await client.post(url + "/sources", json={}, headers=headers))
    assert calls == ["101", "101"]
    if change == "conflict":
        assert not checked["values"] and checked["status"] == "incompatible_response"
    else:
        assert checked["values"] == initial["values"]
    async with sec_db() as session:
        assert (await session.get(Series, sid)).title == "Test series"
    assert not (folder / "series.json").exists()


async def test_comparison_rejects_wrong_identity_and_ignores_unverified_link(
    authenticated_client, sidecar_target, monkeypatch, sec_db
):
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.metadata_identity import SeriesExternalIdentity, SeriesProviderObservation
    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderSeriesRead, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    sid, _, _ = sidecar_target
    seen = []

    async def wrong(self, source, external_id):
        seen.append(source)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderSeriesRead(
                source=source,
                external_id="999",
                identity_namespace=source.identity_namespace,
                title="Wrong series",
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "series", wrong)
    monkeypatch.setattr(MetadataSourceRegistry, "_unavailable", lambda *args, **kwargs: None)
    url = endpoint(sid) + "/sources"
    result = await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    row = result.json()["sources"][0]
    assert row["status"] == "incompatible_response" and not row["values"]
    async with sec_db.begin() as session:
        assert await session.scalar(select(SeriesProviderObservation)) is None
        link = await session.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        link.verification_state = IdentityVerificationState.STALE
    seen.clear()
    assert (await authenticated_client.get(url)).json() == {"sources": [], "can_fetch": False}
    assert not seen


async def approve(client, series_id, body):
    preview = await client.post(endpoint(series_id) + "/preview", json=body, headers=csrf(client))
    assert preview.status_code == 200, preview.text
    assert preview.json()["ready"]
    response = await client.post(
        endpoint(series_id) + "/write",
        json={**body, "review_key": preview.json()["review_key"]},
        headers=csrf(client),
    )
    assert response.status_code == 202, response.text
    return response.json()


@pytest.mark.parametrize(
    "backend,disconnected", [("postgresql", True), ("postgresql", False), ("sqlite", False)]
)
async def test_editor_reports_only_interrupted_postgres_writes_as_unconfirmed(
    monkeypatch, backend, disconnected
):
    from pullbox.api.v1 import series_metadata_links as api
    from pullbox.core.exceptions import PullboxError
    from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorApproval

    failure = DBAPIError(
        None, None, RuntimeError("private driver diagnostics"), connection_invalidated=disconnected
    )
    session = Mock()
    session.scalar = AsyncMock(return_value=None)
    session.get_bind.return_value.dialect.name = backend
    save = AsyncMock(side_effect=failure)
    monkeypatch.setattr(api, "save_series_editor", save)
    approval = SeriesMetadataEditorApproval(mode="library_only", edits={}, review_key="a" * 64)
    expected = PullboxError if backend == "postgresql" and disconnected else DBAPIError
    with pytest.raises(expected) as caught:
        await api.editor_write(1, approval, session, Mock(username="reader"))
    save.assert_awaited_once()
    if expected is PullboxError:
        assert (
            caught.value.status_code == 503
            and caught.value.code == "SERIES_METADATA_SAVE_UNCONFIRMED"
        )
        assert "private" not in str(caught.value)
    else:
        assert caught.value is failure


async def test_default_save_commits_canonical_and_durable_sidecar_job(
    authenticated_client, sidecar_target, sec_db, metadata_queue, monkeypatch
):
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    async def forbidden(*args, **kwargs):
        raise AssertionError("Series editing must never fetch providers")

    monkeypatch.setattr(MetadataSourceRegistry, "series", forbidden)
    series_id, folder, _ = sidecar_target
    body = {"edits": {"title": {"action": "set", "value": "Corrected display title"}}}
    receipt = await approve(authenticated_client, series_id, body)
    assert receipt["library_saved"] is True
    assert not (folder / "series.json").exists()
    async with sec_db() as session:
        series = await session.get(Series, series_id)
        assert series.title == "Corrected display title"
        assert series.sort_title == "test series"
        assert series.issue_count == 3
        assert series.comicvine_id == 42
        assert series.path == str(folder)
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        snapshot = MetadataSnapshot.model_validate_json(baseline.snapshot_json)
        assert next(o for o in snapshot.origins if o.field == "title").user_override
    await metadata_queue.dispatch_next()
    saved = json.loads((folder / "series.json").read_bytes())
    assert saved["name"] == "Corrected display title"
    assert saved["pullbox"]["snapshot"] == snapshot.model_dump(mode="json")
    report = await authenticated_client.get(endpoint(series_id) + "/job")
    assert report.json()["job"]["state"] == "COMPLETED", report.text
    assert report.json()["targets"][0]["state"] == "COMPLETED"
    assert not report.json()["retryable"]


async def test_library_only_never_inspects_invalid_sidecars(
    authenticated_client, sidecar_target, metadata_queue, monkeypatch
):
    from pullbox.services import series_sidecar

    series_id, folder, _ = sidecar_target
    path = folder / "series.json"
    path.write_bytes(b"not json, deliberately unreadable")

    def forbidden(*args, **kwargs):
        raise AssertionError("Library-only editing must not inspect sidecars")

    monkeypatch.setattr(series_sidecar, "_inspect_all", forbidden)
    await approve(
        authenticated_client,
        series_id,
        {"mode": "library_only", "edits": {"description": {"action": "clear"}}},
    )
    await metadata_queue.dispatch_next()
    assert path.read_bytes() == b"not json, deliberately unreadable"


@pytest.mark.parametrize("already_volume", [False, True])
async def test_preview_apply_volume_types_preserves_exceptions_and_files(
    authenticated_client, sidecar_target, sec_db, metadata_queue, already_volume
):
    from pullbox.models.issue import IssueType
    from pullbox.models.series import SeriesType
    from pullbox.services.search_targets import load_issue_search_target

    sid, folder, _ = sidecar_target
    original = folder / "Bone 01.cbz"
    original.write_bytes(b"original comic bytes")
    async with sec_db.begin() as session:
        series = await session.get(Series, sid)
        series.series_type = SeriesType.STANDARD
        rows = [
            Issue(series_id=sid, issue_number=i, title=title, issue_type=kind, metadata_source=src)
            for i, (title, kind, src) in enumerate(
                [
                    ("Out From Boneville", IssueType.ISSUE, "pullbox_catalog"),
                    ("The Great Cow Race", IssueType.ISSUE, None),
                    ("Annual", IssueType.ANNUAL, None),
                    ("Special", IssueType.ISSUE, "comicvine"),
                    ("Explicit import", IssueType.ISSUE, "provisional_import"),
                    ("Hardcover", IssueType.HC, None),
                ],
                start=1,
            )
        ]
        session.add_all(rows)
        await session.flush()
        iid = rows[0].id
        session.add(
            LibraryFile(
                issue_id=iid,
                library_root_id=series.library_root_id,
                file_path=str(original),
                file_name=original.name,
                file_size=original.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
            )
        )
    body = {"mode": "library_only", "edits": {"series_type": {"action": "set", "value": "volume"}}}
    if already_volume:
        await approve(authenticated_client, sid, body)
        body["edits"]["series_type"] = {"action": "library"}
    body["apply_volume_to_issues"] = True
    path = endpoint(sid)
    preview = await authenticated_client.post(
        path + "/preview", json=body, headers=csrf(authenticated_client)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["volume_issue_count"] == 2
    async with sec_db() as session:
        assert (await load_issue_search_target(session, iid)).issue_type == IssueType.ISSUE
    async with sec_db.begin() as session:
        # The count stays at two, but one of the approved targets changes.
        (await session.get(Issue, iid)).issue_type = IssueType.ANNUAL
        session.add(Issue(series_id=sid, issue_number=7, title="Ghost Circles"))
    stale = await authenticated_client.post(
        path + "/write",
        json={**body, "review_key": preview.json()["review_key"]},
        headers=csrf(authenticated_client),
    )
    assert stale.status_code == 409
    async with sec_db.begin() as session:
        assert (await session.get(Series, sid)).series_type == (
            SeriesType.VOLUME if already_volume else SeriesType.STANDARD
        )
        (await session.get(Issue, iid)).issue_type = IssueType.ISSUE
    await approve(authenticated_client, sid, body)
    async with sec_db() as session:
        assert (await session.get(Series, sid)).series_type == SeriesType.VOLUME
        assert await session.scalar(
            select(LibraryFile.file_path).where(LibraryFile.issue_id == iid)
        ) == str(original)
        assert (await load_issue_search_target(session, iid)).issue_type == IssueType.VOLUME
        assert list(
            await session.scalars(
                select(Issue.issue_type).where(Issue.series_id == sid).order_by(Issue.issue_number)
            )
        ) == [
            IssueType.VOLUME,
            IssueType.VOLUME,
            IssueType.ANNUAL,
            IssueType.ISSUE,
            IssueType.ISSUE,
            IssueType.HC,
            IssueType.VOLUME,
        ]
    assert original.read_bytes() == b"original comic bytes"
    assert not (folder / "series.json").exists()


@pytest.mark.parametrize("edits", [{}, {"series_type": {"action": "set", "value": "annual"}}])
async def test_issue_volume_correction_requires_explicit_series_volume(
    authenticated_client, sidecar_target, edits
):
    sid, _, _ = sidecar_target
    response = await authenticated_client.post(
        endpoint(sid) + "/preview",
        headers=csrf(authenticated_client),
        json={"mode": "library_only", "edits": edits, "apply_volume_to_issues": True},
    )
    assert response.status_code == 409
    assert "Select Volume" in response.text


async def test_opening_snapshot_keys_ignore_edits_but_detect_library_and_sidecar_changes(
    authenticated_client, sidecar_target, sec_db
):
    series_id, folder, _ = sidecar_target

    async def preview(**body):
        result = await authenticated_client.post(
            endpoint(series_id) + "/preview", json=body, headers=csrf(authenticated_client)
        )
        assert result.status_code == 200, result.text
        return result.json()

    opened = await preview()
    edited = await preview(edits={"title": {"action": "library"}})
    assert edited["library_key"] == opened["library_key"]
    assert edited["destination_key"] == opened["destination_key"]
    assert edited["review_key"] != opened["review_key"]
    (folder / "series.json").write_text('{"custom":"changed while editing"}')
    changed = await preview()
    assert changed["library_key"] == opened["library_key"]
    assert changed["destination_key"] != opened["destination_key"]
    async with sec_db() as session:
        (await session.get(Series, series_id)).title = "Refreshed elsewhere"
        await session.commit()
    library = await preview(mode="library_only")
    assert library["library_key"] != opened["library_key"]
    assert library["destination_key"] is None


async def test_editor_stale_approval_and_csrf_fail_without_saving(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    body = {"edits": {"title": {"action": "set", "value": "Reviewed"}}}
    assert (
        await authenticated_client.post(endpoint(series_id) + "/preview", json=body)
    ).status_code == 403
    preview = await authenticated_client.post(
        endpoint(series_id) + "/preview", json=body, headers=csrf(authenticated_client)
    )
    assert preview.status_code == 200, preview.text
    (folder / "series.json").write_text('{"custom":"New note"}')
    response = await authenticated_client.post(
        endpoint(series_id) + "/write",
        json={**body, "review_key": preview.json()["review_key"]},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 409, response.text
    async with sec_db() as session:
        assert (await session.get(Series, series_id)).title == "Test series"


@pytest.mark.parametrize(
    "edits",
    [
        {"issue_count": {"action": "set", "value": 7}},
        {"comicvine_id": {"action": "set", "value": 99}},
        {"title": {"action": "clear"}},
        {"title": {"action": "set", "value": "   "}},
        {"year_start": {"action": "set", "value": True}},
        {"status": {"action": "set", "value": "bogus"}},
        {"series_type": {"action": "set", "value": "bogus"}},
        {"volume": {"action": "reset", "value": "injected"}},
        {"title": {"action": "set", "value": [{"name": "The Harbor", "language": "en"}]}},
        *[
            {"publication_titles": {"action": "set", "value": value}}
            for value in (
                [],
                [{"name": "Name"}],
                [{"name": "Name", "language": "en-US"}],
                [{"name": "Name", "language": "en", "id": 12}],
                [{"name": "Line\nbreak", "language": "en"}],
                [{"name": "4050-12345", "language": "en"}],
                [{"name": "Name", "language": "en"}, {"name": "NAME", "language": "en"}],
                [{"name": str(i), "language": "en"} for i in range(129)],
            )
        ],
    ],
)
async def test_protected_or_invalid_fields_are_rejected(
    authenticated_client, sidecar_target, edits
):
    series_id, _, _ = sidecar_target
    response = await authenticated_client.post(
        endpoint(series_id) + "/preview", json={"edits": edits}, headers=csrf(authenticated_client)
    )
    assert response.status_code in {409, 422}, response.text


async def test_select_all_library_keeps_empty_optional_fields(
    authenticated_client, sidecar_target, metadata_queue
):
    series_id, _, _ = sidecar_target
    preview = await authenticated_client.post(
        endpoint(series_id) + "/preview", json={}, headers=csrf(authenticated_client)
    )
    assert preview.status_code == 200, preview.text
    editable = [field for field in preview.json()["editor_fields"] if field["editable"]]
    assert any(field["current"] == "" for field in editable)
    body = {
        "edits": {field["key"].removeprefix("series."): {"action": "library"} for field in editable}
    }
    await approve(authenticated_client, series_id, body)


async def test_partial_retry_retains_only_failed_destinations_without_resaving_library(
    authenticated_client, sidecar_target, sec_db, metadata_queue, monkeypatch
):
    from pullbox.services import series_sidecar
    from pullbox.services.series_metadata_editor import read_editor_plan

    series_id, first, root_path = sidecar_target
    second = root_path / "Second"
    second.mkdir()
    comic = second / "issue.cbz"
    comic.write_bytes(b"Untouched comic bytes")
    async with sec_db.begin() as session:
        series = await session.get(Series, series_id)
        issue = Issue(series_id=series_id, issue_number=1)
        session.add(issue)
        await session.flush()
        session.add(
            LibraryFile(
                file_path=str(comic),
                file_name=comic.name,
                file_format=FileFormat.CBZ,
                file_size=comic.stat().st_size,
                file_modified_at=datetime.now(UTC),
                issue_id=issue.id,
                library_root_id=series.library_root_id,
            )
        )
    original = series_sidecar._stage

    def fail_second(target):
        if target.location.directory == str(second):
            raise OSError("Test full disk")
        return original(target)

    monkeypatch.setattr(series_sidecar, "_stage", fail_second)
    receipt = await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"title": {"action": "set", "value": "Saved despite partial sidecar failure"}},
        },
    )
    await metadata_queue.dispatch_next()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["partial"] and report["retryable"]
    assert {target["state"] for target in report["targets"]} == {"COMPLETED", "FAILED"}
    assert report["job"]["message"] == "Library changes are saved. 1 file needs a retry."
    panel = await authenticated_client.get(f"/htmx/utilities/jobs/{receipt['job_id']}/detail")
    assert f'href="/series/{series_id}"' in panel.text
    assert "series.json" in panel.text and "Test full disk" not in panel.text
    first_bytes, first_stat = (first / "series.json").read_bytes(), (first / "series.json").stat()
    async with sec_db() as session:
        items = list(
            await session.scalars(
                select(UtilityJobItem).where(UtilityJobItem.job_id == receipt["job_id"])
            )
        )
        assert {json.loads(item.after_state)["outcome"] for item in items} == {"saved", "failed"}
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        revision = baseline.revision
    monkeypatch.setattr(series_sidecar, "_stage", original)
    response = await authenticated_client.post(
        endpoint(series_id) + "/retry",
        json={"job_id": receipt["job_id"]},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 202, response.text
    async with sec_db() as session:
        job = await session.get(UtilityJob, response.json()["job_id"])
        plan = read_editor_plan(json.loads(job.config))
        assert [target.location.directory for target in plan.targets] == [str(second)]
    await metadata_queue.dispatch_next()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert not report["partial"] and not report["retryable"]
    assert (second / "series.json").exists()
    assert ((first / "series.json").read_bytes(), (first / "series.json").stat()) == (
        first_bytes,
        first_stat,
    )
    assert comic.read_bytes() == b"Untouched comic bytes"
    async with sec_db() as session:
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        assert baseline.revision == revision


async def test_cancel_before_dispatch_keeps_saved_library_and_can_retry_original_target(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    receipt = await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"volume": {"action": "set", "value": "2"}},
        },
    )
    async with sec_db.begin() as session:
        await metadata_queue.cancel_job(session, receipt["job_id"])
    await metadata_queue.dispatch_next()
    assert not (folder / "series.json").exists()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["job"]["state"] == "CANCELLED"
    assert report["library_saved"] and report["retryable"]
    async with sec_db() as session:
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        assert MetadataSnapshot.model_validate_json(baseline.snapshot_json).values.volume == "2"
    response = await authenticated_client.post(
        endpoint(series_id) + "/retry",
        json={"job_id": receipt["job_id"]},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 202, response.text
    await metadata_queue.dispatch_next()
    assert (folder / "series.json").exists()


async def test_blocked_sidecar_is_visible_but_never_automatically_retryable(
    authenticated_client, sidecar_target, metadata_queue
):
    series_id, folder, _ = sidecar_target
    path = folder / "series.json"
    path.write_bytes(b"Invalid sidecar, preserve exactly")
    await approve(
        authenticated_client,
        series_id,
        {
            "edits": {"language": {"action": "set", "value": "en"}},
        },
    )
    await metadata_queue.dispatch_next()
    report = (await authenticated_client.get(endpoint(series_id) + "/job")).json()
    assert report["partial"] and not report["retryable"]
    assert not report["warnings"] and report["targets"][0]["reason"]
    assert report["job"]["message"] == "Library changes are saved. 1 folder was left unchanged."
    assert report["targets"][0]["state"] == "SKIPPED"
    assert path.read_bytes() == b"Invalid sidecar, preserve exactly"


async def test_saved_sidecar_source_is_server_bound_and_never_provider_attributed(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    (folder / "series.json").write_text('{"ComicID":42,"description":"Saved description"}')
    preview = await authenticated_client.post(
        endpoint(series_id) + "/preview", json={}, headers=csrf(authenticated_client)
    )
    assert preview.status_code == 200, preview.text
    field = next(
        field for field in preview.json()["editor_fields"] if field["key"] == "series.description"
    )
    source = next(source for source in field["sources"] if source["token"] != "library")
    assert source["value"] == "Saved description"
    assert field["label"] == "Description"
    rejected = await authenticated_client.post(
        endpoint(series_id) + "/preview",
        json={
            "edits": {
                "description": {"action": "sidecar", "source": source["token"], "value": "Injected"}
            }
        },
        headers=csrf(authenticated_client),
    )
    assert rejected.status_code == 422, rejected.text
    rejected = await authenticated_client.post(
        endpoint(series_id) + "/preview",
        json={"edits": {"description": {"action": "library"}}},
        headers=csrf(authenticated_client),
    )
    assert rejected.status_code == 409, rejected.text
    await approve(
        authenticated_client,
        series_id,
        {"edits": {"description": {"action": "sidecar", "source": source["token"]}}},
    )
    async with sec_db() as session:
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        snapshot = MetadataSnapshot.model_validate_json(baseline.snapshot_json)
        assert snapshot.values.description == "Saved description"
        origin = next(origin for origin in snapshot.origins if origin.field == "description")
        assert origin.user_override and origin.source is None


async def test_copy_json_to_library_only_does_not_bind_or_write_destination(
    authenticated_client, sidecar_target, metadata_queue, sec_db
):
    sid, folder, _ = sidecar_target
    file = folder / "series.json"
    file.write_text('{"ComicID":42,"description":"Copy me"}')
    response = await authenticated_client.post(
        endpoint(sid) + "/preview?include_file_sources=true",
        json={"mode": "library_only"},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 200, response.text
    metadata = response.json()
    assert metadata["targets"] == [] and metadata["destination_key"] is None
    field = next(f for f in metadata["editor_fields"] if f["key"] == "series.description")
    choice = next(s for s in field["sources"] if s["token"] != "library")
    selected = choice["value"]
    assert selected == "Copy me"
    file.write_text('{"ComicID":42,"description":"Changed after the selection"}')
    before = file.stat(), file.read_bytes()
    await approve(
        authenticated_client,
        sid,
        {
            "mode": "library_only",
            "edits": {
                "description": {
                    "action": "set",
                    "value": selected,
                    "protect_from_refresh": False,
                    "selection": {"source": "series.json", "proof": choice["proof"]},
                }
            },
        },
    )
    await metadata_queue.dispatch_next()
    async with sec_db() as db:
        assert (await db.get(Series, sid)).description == "Copy me"
    reopened = await authenticated_client.post(
        endpoint(sid) + "/preview",
        json={"mode": "library_only"},
        headers=csrf(authenticated_client),
    )
    saved = next(f for f in reopened.json()["editor_fields"] if f["key"] == "series.description")
    assert saved["current_source_label"] == "series.json" and not saved["overridden"]
    assert file.stat().st_mtime_ns == before[0].st_mtime_ns
    assert file.read_bytes() == before[1]


async def test_job_creation_failure_rolls_back_canonical_save(
    authenticated_client, sidecar_target, sec_db, metadata_queue, monkeypatch
):
    series_id, _, _ = sidecar_target
    body = {
        "mode": "library_only",
        "edits": {"title": {"action": "set", "value": "Must roll back"}},
    }
    preview = await authenticated_client.post(
        endpoint(series_id) + "/preview", json=body, headers=csrf(authenticated_client)
    )
    assert preview.status_code == 200, preview.text

    async def fail(*args, **kwargs):
        raise ValueError("Test job admission failure")

    monkeypatch.setattr(metadata_queue, "create_job", fail)
    response = await authenticated_client.post(
        endpoint(series_id) + "/write",
        json={**body, "review_key": preview.json()["review_key"]},
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 409, response.text
    async with sec_db() as session:
        assert (await session.get(Series, series_id)).title == "Test series"
        assert (
            await session.scalar(
                select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
            )
            is None
        )


async def test_unrelated_unsupported_artwork_does_not_block_canonical_correction(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    async with sec_db.begin() as session:
        (await session.get(Series, series_id)).cover_url = "data:image/png;base64,fixture"
    await approve(
        authenticated_client,
        series_id,
        {"mode": "library_only", "edits": {"title": {"action": "set", "value": "Display only"}}},
    )
    await metadata_queue.dispatch_next()
    async with sec_db() as session:
        assert (await session.get(Series, series_id)).cover_url == "data:image/png;base64,fixture"
    assert not (folder / "series.json").exists()


async def test_repeated_selected_value_keeps_sidecar_provenance_equal_to_saved_baseline(
    authenticated_client, sidecar_target, sec_db, metadata_queue
):
    series_id, folder, _ = sidecar_target
    body = {"edits": {"title": {"action": "set", "value": "Correction"}}}
    for _ in range(2):
        await approve(authenticated_client, series_id, body)
        await metadata_queue.dispatch_next()
    async with sec_db() as session:
        baseline = await session.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == series_id)
        )
        snapshot = json.loads(baseline.snapshot_json)
    assert json.loads((folder / "series.json").read_bytes())["pullbox"]["snapshot"] == snapshot

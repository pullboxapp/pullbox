"""Source-aware Add Series uses server metadata, real auth and committed side effects."""

import json
import os
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from pullbox.core.events import EventBus, SeriesAdded
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.schemas.metadata_sources import SourceCapability
from pullbox.services.metadata_discovery import SourceRegistration
from tests.api.test_metadata_sources_api import csrf, policy
from tests.unit.test_metron_source import envelope, issue_row, series_row, source

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def source_add_setup(authenticated_client, sec_db, monkeypatch, tmp_path):
    from pullbox.api.v1 import series as routes
    from pullbox.providers.metadata import sources

    policies = await authenticated_client.get("/api/v1/metadata/sources")
    assert policies.status_code == 200
    current = next(row for row in policies.json() if row["source"] == "metron_api")
    saved = await authenticated_client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(revision=current["revision"], credential="synthetic-token"),
        headers=csrf(authenticated_client),
    )
    assert saved.status_code == 200, saved.text
    root_path = tmp_path / "managed"
    root_path.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Test", path=str(root_path), allow_managed_writes=True)
        session.add(root)
        await session.merge(SystemConfig(key="search_on_add_default", value="true"))
        await session.flush()
        root_id = root.id
    calls = []
    responses = []
    profile = {**series_row(8), "name": "Fixture 8", "cv_id": None, "gcd_id": None}

    def handle(request):
        calls.append(request)
        if request.url.path == "/api/series/8/":
            return httpx.Response(200, json=profile)
        assert request.url.path == "/api/series/8/issue_list/"
        if responses:
            return responses.pop(0)
        return httpx.Response(
            200,
            json=envelope(
                [
                    issue_row(100, "13a"),
                    issue_row(101, "13b"),
                    issue_row(102, "50-x"),
                ]
            ),
        )

    original = sources.metadata_sources
    monkeypatch.setattr(
        sources,
        "metadata_sources",
        lambda: {
            **original(),
            MetadataSource.METRON_API: SourceRegistration(
                frozenset({SourceCapability.SERIES_DETAILS, SourceCapability.ISSUE_LIST}),
                lambda _: source(handle),
            ),
        },
    )
    events = []
    bus = EventBus()

    async def observe(event):
        async with sec_db() as session:
            found = await session.get(Series, event.series_id)
            assert found is not None and Path(found.path).is_dir()
        events.append(event)

    bus.subscribe(SeriesAdded, observe)
    monkeypatch.setattr(routes, "get_event_bus", lambda: bus)

    async def no_legacy(_session):
        pytest.fail("A source Add must not construct a ComicVine service")

    monkeypatch.setattr(routes, "_build_series_service", no_legacy)

    async def covers_dir(_session):
        return tmp_path / "covers"

    monkeypatch.setattr("pullbox.services.cover_cache_service.resolve_covers_dir", covers_dir)
    return {
        "body": {
            "source": "metron_api",
            "external_id": "8",
            "source_revision": saved.json()["revision"],
            "library_root_id": root_id,
        },
        "calls": calls,
        "responses": responses,
        "profile": profile,
        "events": events,
        "root": root_path,
    }


async def test_add_native_series_uses_full_server_catalog_and_is_repeat_safe(
    authenticated_client,
    source_add_setup,
    sec_db,
):
    fixture = source_add_setup
    response = await authenticated_client.post(
        "/api/v1/series", json=fixture["body"], headers=csrf(authenticated_client)
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["comicvine_id"] is None and data["title"] == "Fixture 8"
    assert data["issue_count"] == 3 and data["issue_catalog_state"] == "complete"
    assert data["wanted_count"] == 3 and data["monitored"] is True
    assert Path(data["path"]).is_dir() and len(fixture["events"]) == 1
    assert not (Path(data["path"]) / "series.json").exists()
    again = await authenticated_client.post(
        "/api/v1/series", json=fixture["body"], headers=csrf(authenticated_client)
    )
    assert again.status_code == 201 and again.json()["id"] == data["id"]
    assert len(fixture["events"]) == 1
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 1
        assert await session.scalar(select(func.count()).select_from(Issue)) == 3


async def test_complete_series_requires_interactive_preview_and_skips_new_issues(
    authenticated_client, source_add_setup, sec_db
):
    from pullbox.models.series import IssueCatalogState

    fixture = source_add_setup
    fixture["responses"].append(httpx.Response(200, json=envelope([issue_row(100, "13a")])))
    client = authenticated_client
    saved = await client.post("/api/v1/series", json=fixture["body"], headers=csrf(client))
    assert saved.status_code == 201, saved.text
    sid = saved.json()["id"]
    url = f"/api/v1/series/{sid}/completion"
    async with sec_db.begin() as session:
        series = await session.get(Series, sid)
        series.issue_catalog_state = IssueCatalogState.PARTIAL
        series.metadata_source = "metron_api_partial"
    assert "Complete series" in (await client.get(f"/series/{sid}")).text
    assert (await client.post(url + "/preview", json={})).status_code == 403
    preview = await client.post(url + "/preview", json={}, headers=csrf(client))
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["existing"] == 1 and len(plan["additions"]) == 2
    request = {"source": plan["source"], "external_id": plan["external_id"], "token": plan["token"]}
    assert (
        await client.post(url, json={**request, "monitored": True}, headers=csrf(client))
    ).status_code == 422
    saved = await client.post(url, json=request, headers=csrf(client))
    assert saved.status_code == 200, saved.text
    assert saved.json()["added"] == 2
    assert (await client.post(url, json=request, headers=csrf(client))).status_code == 409
    assert "Complete series" not in (await client.get(f"/series/{sid}")).text
    async with sec_db() as session:
        assert sorted(await session.scalars(select(Issue.status))) == [
            "skipped",
            "skipped",
            "wanted",
        ]
    assert len(fixture["events"]) == 1


@pytest.mark.parametrize("detached", [False, True])
async def test_add_then_preview_and_confirm_only_exact_missing_chapters(
    authenticated_client, source_add_setup, sec_db, detached
):
    import re

    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.models.story_arc import IssueStoryArc, StoryArcResolutionState, StoryArcSourceKind
    from pullbox.services.story_arc_service import StoryArcService

    service = StoryArcService()
    async with sec_db.begin() as db:
        arc = await service.create(db, name="Missing catalog siblings")
        other = await service.create(db, name="Other reading order")
        members = []
        for target, parent, provider, key in (
            (arc, "8", "metron", "100"),
            (arc, "8", "metron", "101"),
            (arc, "8", "gcd", "102"),
            (arc, "7", "metron", "102"),
            (other, "8", "metron", "100"),
            (arc, "8", "metron", "999"),
        ):
            chapter = await service.add_membership(
                db,
                target.id,
                issue_id=None,
                sequence_number=len(members) + 1,
                source_issue_number_text="13a",
                source_kind=StoryArcSourceKind.PROVIDER,
            )
            chapter.source_issue_id, chapter.source_series_id = key, parent
            chapter.source_series_name = "Fixture 8"
            chapter.evidence = {"provider": provider}
            if detached:
                chapter.resolution_state = StoryArcResolutionState.RESOLVED
                chapter.sync_eligible = True
            members.append(chapter.id)
        api = f"/api/v1/story-arcs/{arc.id}"
        url = f"/story-arcs/{arc.id}/memberships/{members[0]}/exact-matches"
    client = authenticated_client
    counts = (await client.get(api)).json()
    assert (counts["resolved_count"], counts["missing_count"]) == (0, 5)
    rows = (await client.get(f"{api}/memberships")).json()["items"]
    assert len(rows) == 5
    assert all(row["resolution_state"] == "missing" and not row["sync_eligible"] for row in rows)
    direct = await client.get(url, follow_redirects=False)
    assert direct.status_code == 303 and f"review_member={members[0]}" in direct.headers["location"]
    inline = {"HX-Request": "true"}
    empty = await client.get(url, headers=inline)
    assert "Add series and return" in empty.text and "<html" not in empty.text
    response = await client.post(
        "/api/v1/series", json=source_add_setup["body"], headers=csrf(client)
    )
    assert response.status_code == 201, response.text
    page = await client.get(url, headers=inline)
    assert "Link 2 exact matches" in page.text
    assert "Chapter 1" in page.text and "Chapter 2" in page.text
    assert "fixture 8 #13a" in page.text.lower() and "fixture 8 #13b" in page.text.lower()

    def confirmation(html):
        return {
            key: re.search(rf'name="{key}" value="([^"]+)"', html)[1]
            for key in ("revision", "fingerprint")
        }

    async with sec_db.begin() as db:
        assert not any(await db.scalars(select(IssueStoryArc.issue_id)))
        claim = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "101")
        )
        claim.verification_state = IdentityVerificationState.STALE
    stale = await client.post(
        url, data=confirmation(page.text), headers=csrf(client), follow_redirects=False
    )
    assert stale.status_code == 303 and "changed=1" in stale.headers["location"]
    stale_inline = await client.post(
        url, data=confirmation(page.text), headers={**csrf(client), **inline}
    )
    assert stale_inline.status_code == 200 and "Nothing was linked" in stale_inline.text
    async with sec_db() as db:
        assert not any(await db.scalars(select(IssueStoryArc.issue_id)))
    current = await client.get(url, headers=inline)
    assert "Link this issue" in current.text
    saved = await client.post(
        url, data=confirmation(current.text), headers=csrf(client), follow_redirects=False
    )
    assert saved.status_code == 303 and "chapters-linked" in saved.headers["location"]
    unmatched = await client.get(
        url.replace(f"/{members[0]}/exact", f"/{members[1]}/exact"), headers=inline
    )
    assert (
        "Review linked series" in unmatched.text and "Add series and return" not in unmatched.text
    )
    async with sec_db() as db:
        assert (
            list(
                await db.scalars(
                    select(IssueStoryArc.id).where(IssueStoryArc.issue_id.is_not(None))
                )
            )
            == members[:1]
        )


@pytest.mark.parametrize("interruption", ["none", "sidecar", "folder", "import", "identity"])
async def test_add_writes_only_first_sidecar_in_original_committed_folder(
    authenticated_client, source_add_setup, sec_db, interruption
):
    from pullbox.api.v1 import series as routes
    from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
    from pullbox.models.metadata_baseline import SeriesMetadataBaseline
    from pullbox.models.metadata_identity import SeriesExternalIdentity

    fixture = source_add_setup
    bus = routes.get_event_bus()
    committed = []

    async def between_commit_and_output(event):
        async with sec_db.begin() as session:
            folder = Path((await session.get(Series, event.series_id)).path)
            assert not (folder / "series.json").exists()
            if interruption == "sidecar":
                (folder / "series.json").write_text('{"custom":"other writer"}')
            elif interruption == "folder":
                folder.rename(folder.with_name(folder.name + ".original"))
                folder.mkdir()
            elif interruption == "identity":
                verified = await session.scalar(
                    select(SeriesExternalIdentity).where(
                        SeriesExternalIdentity.series_id == event.series_id
                    )
                )
                verified.external_id = "9"
                baseline = await session.scalar(
                    select(SeriesMetadataBaseline).where(
                        SeriesMetadataBaseline.series_id == event.series_id
                    )
                )
                saved = json.loads(baseline.snapshot_json)
                saved["identities"][0]["external_id"] = "9"
                saved["origins"] = []
                baseline.snapshot_json = json.dumps(saved)
            elif interruption == "import":
                session.add(
                    ImportJob(
                        source_path=str(folder),
                        source_type=ImportSourceType.FILESYSTEM,
                        status=ImportJobStatus.IMPORTING,
                    )
                )
        committed.append(event.series_id)

    bus.subscribe(SeriesAdded, between_commit_and_output)
    body = {**fixture["body"], "create_series_json": True}
    result = await authenticated_client.post(
        "/api/v1/series", json=body, headers=csrf(authenticated_client)
    )
    assert result.status_code == 201, result.text
    folder = Path(result.json()["path"])
    assert committed == [result.json()["id"]]
    sidecar = folder / "series.json"
    if interruption == "none":
        assert sidecar.is_file()
        assert result.headers["X-Pullbox-Series-Json"] == "created"
        data = json.loads(sidecar.read_bytes())["pullbox"]["snapshot"]
        assert data["values"]["title"] == "Fixture 8"
        assert {ref["namespace"]: ref["external_id"] for ref in data["identities"]} == {
            "metron": "8"
        }
        sidecar.unlink()
    else:
        assert result.headers["X-Pullbox-Series-Json"] == "review"
    if interruption == "identity":
        assert not sidecar.exists()
        return
    again = await authenticated_client.post(
        "/api/v1/series", json=body, headers=csrf(authenticated_client)
    )
    assert again.status_code == 201 and again.json()["id"] == result.json()["id"]
    assert again.headers["X-Pullbox-Series-Json"] == "existing"
    assert len(fixture["events"]) == 1
    if interruption == "sidecar":
        assert sidecar.read_text() == '{"custom":"other writer"}'
    else:
        assert not sidecar.exists()
    assert not list(fixture["root"].rglob(".pullbox-series-*.tmp"))


async def test_sidecar_add_requires_operator_and_root_before_provider_reads(
    authenticated_client, unauthenticated_client, source_add_setup, sec_api_key
):
    fixture = source_add_setup
    body = {**fixture["body"], "create_series_json": True}
    forbidden = await unauthenticated_client.post(
        "/api/v1/series", json=body, headers={"X-API-Key": sec_api_key}
    )
    assert forbidden.status_code in {401, 403}, forbidden.text
    missing_root = await authenticated_client.post(
        "/api/v1/series", json={**body, "library_root_id": None}, headers=csrf(authenticated_client)
    )
    assert missing_root.status_code == 422
    assert not fixture["calls"] and not list(fixture["root"].iterdir())


async def test_untagged_review_add_uses_real_catalog_then_explicit_issue_and_rollback(
    authenticated_client, source_add_setup, sec_db, tmp_path, monkeypatch
):
    import zipfile
    from unittest.mock import AsyncMock

    from pullbox.models.import_job import ImportedFile, ImportedFileStatus
    from pullbox.schemas.import_job import ConfirmImportRequest, ImportJobCreate
    from tests.integration.test_metron_folder_import import _service
    from tests.ui.test_import_library_search import discovery
    from tests.ui.test_import_review_file_routes import token

    fixture = source_add_setup
    comic = tmp_path / "incoming" / "Unsorted" / "unidentified.cbz"
    comic.parent.mkdir(parents=True)
    with zipfile.ZipFile(comic, "w") as archive:
        archive.writestr("001.jpg", b"synthetic page one")
        archive.writestr("002.jpg", b"synthetic page two")
    original = comic.read_bytes()
    service = _service()
    async with sec_db() as session:
        job = await service.create_job(
            session,
            ImportJobCreate(
                source_type="filesystem",
                source_path=str(tmp_path / "incoming"),
                target_library_root_id=fixture["body"]["library_root_id"],
            ),
        )
        await service.start_scan(session, job.id)
        file = await session.scalar(
            select(ImportedFile).where(ImportedFile.import_job_id == job.id)
        )
        job_id, parent_id, file_id = job.id, file.import_series_id, file.id
    monkeypatch.setattr(
        "pullbox.ui.series_routes.search_snapshot",
        AsyncMock(return_value=discovery(identifier="8")),
    )
    result = await authenticated_client.get(
        f"/import/{job_id}/series/{parent_id}/review-library-search?q=Fixture"
    )
    assert result.status_code == 200
    assert "Preview &amp; add" in result.text
    preview = await authenticated_client.post(
        "/api/v1/metadata/series/preview",
        json={key: value for key, value in fixture["body"].items() if key != "source_revision"},
        headers=csrf(authenticated_client),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["issues"]["data"]["total"] == 3
    added = await authenticated_client.post(
        "/api/v1/series", json=fixture["body"], headers=csrf(authenticated_client)
    )
    assert added.status_code == 201, added.text
    series_id = added.json()["id"]
    async with sec_db() as session:
        file = await session.get(ImportedFile, file_id)
        assert file.status == ImportedFileStatus.NO_MATCH and not file.include_in_import
        issue_id = await session.scalar(
            select(Issue.id).where(
                Issue.series_id == series_id, func.lower(Issue.issue_number_text) == "13a"
            )
        )
    url = f"/import/{job_id}/series/{parent_id}/review-library"
    choice = await authenticated_client.get(f"{url}?library_series_id={series_id}")
    assert choice.status_code == 200
    selected = await authenticated_client.post(
        url,
        data={"token": token(choice.text), "library_series_id": series_id},
        headers=csrf(authenticated_client),
    )
    assert selected.status_code == 200
    url = f"/import/{job_id}/files/{file_id}/assign-native"
    choice = await authenticated_client.get(url + "?q=13a")
    selected = await authenticated_client.post(
        url,
        data={"token": token(choice.text), "issue_id": issue_id},
        headers=csrf(authenticated_client),
    )
    assert selected.status_code == 200, selected.text
    async with sec_db() as session:
        await service.update_file_selection(session, job_id, file_id, include_in_import=True)
        await service.confirm_import(session, job_id, ConfirmImportRequest(series_ids=[parent_id]))
        await service.run_import(session, job_id)
        file = await session.get(ImportedFile, file_id)
        assert file.status == ImportedFileStatus.IMPORTED, file.error_message
        assert await service.rollback_import(session, job_id)
        assert await session.get(Series, series_id) is not None
    assert comic.read_bytes() == original


async def test_add_from_metron_import_rechecks_same_job_and_preserves_series_on_rollback(
    authenticated_client, source_add_setup, sec_db, tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries
    from pullbox.schemas.import_job import ConfirmImportRequest, ImportJobCreate
    from tests.integration.test_metron_folder_import import _archive, _service

    fixture = source_add_setup
    source = tmp_path / "incoming"
    comic = source / "Unsorted" / "unidentified.cbz"
    original = _archive(comic, series_id="8", issue_id="101", number="13b")
    service = _service()
    async with sec_db() as session:
        job = await service.create_job(
            session,
            ImportJobCreate(
                source_type="filesystem",
                source_path=str(source),
                target_library_root_id=fixture["body"]["library_root_id"],
            ),
        )
        await service.start_scan(session, job.id)
        file = (await session.scalars(select(ImportedFile))).one()
        job_id, group_id, file_id = job.id, file.import_series_id, file.id
        assert file.status == ImportedFileStatus.NO_MATCH
        await session.commit()
    assert not fixture["calls"]
    context = await authenticated_client.get(f"/import/{job_id}/series/{group_id}/metron-preview")
    assert context.status_code == 200
    payload = context.json()
    preview = await authenticated_client.post(
        "/api/v1/metadata/series/preview",
        json={key: payload[key] for key in ("source", "external_id", "library_root_id")},
        headers=csrf(authenticated_client),
    )
    assert preview.status_code == 200
    added = await authenticated_client.post(
        "/api/v1/series", json=fixture["body"], headers=csrf(authenticated_client)
    )
    assert added.status_code == 201, added.text
    series_id = added.json()["id"]
    trigger = Mock()
    monkeypatch.setattr("pullbox.tasks.import_task.trigger_import_series_rematch", trigger)
    recheck = await authenticated_client.post(
        f"/import/{job_id}/series/{group_id}/metron-recheck", headers=csrf(authenticated_client)
    )
    assert recheck.status_code == 202, recheck.text
    trigger.assert_called_once_with(job_id, group_id)
    async with sec_db() as session:
        await service.rematch_imported_series_files(session, job_id, group_id)
        file = await session.get(ImportedFile, file_id)
        group = await session.get(ImportedSeries, group_id)
        assert file.status == ImportedFileStatus.MATCHED and not file.include_in_import
        assert group.series_id == series_id
        await service.update_file_selection(session, job_id, file_id, include_in_import=True)
        await service.confirm_import(session, job_id, ConfirmImportRequest(series_ids=[group_id]))
        await service.run_import(session, job_id)
        await session.refresh(file)
        assert file.status == ImportedFileStatus.IMPORTED
        assert await service.rollback_import(session, job_id)
        assert await session.get(Series, series_id) is not None
        assert comic.read_bytes() == original


@pytest.mark.parametrize("invalid_after_preview", [False, True])
@pytest.mark.parametrize("summary_count", [1, 1000001, 1000000000])
async def test_stale_summary_preview_and_final_add_revalidate_the_catalog(
    authenticated_client, source_add_setup, sec_db, invalid_after_preview, summary_count
):
    fixture = source_add_setup
    fixture["profile"]["issue_count"] = summary_count
    complete = envelope([issue_row(100, "1"), issue_row(101, "2")])
    fixture["responses"].append(httpx.Response(200, json=complete))
    preview = await authenticated_client.post(
        "/api/v1/metadata/series/preview",
        json={key: value for key, value in fixture["body"].items() if key != "source_revision"},
        headers=csrf(authenticated_client),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["issues"]["data"]["total"] == 2
    assert preview.json()["series"]["data"]["issue_count"] == summary_count
    assert not list(fixture["root"].iterdir())
    latest = {**complete, "count": 3} if invalid_after_preview else complete
    fixture["responses"].append(httpx.Response(200, json=latest))
    added = await authenticated_client.post(
        "/api/v1/series", json=fixture["body"], headers=csrf(authenticated_client)
    )
    assert added.status_code == (409 if invalid_after_preview else 201), added.text
    assert [call.url.path for call in fixture["calls"]] == [
        "/api/series/8/",
        "/api/series/8/issue_list/",
        "/api/series/8/",
        "/api/series/8/issue_list/",
    ]
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Issue)) == (
            0 if invalid_after_preview else 2
        )
    if invalid_after_preview:
        assert not fixture["events"] and not list(fixture["root"].iterdir())
    else:
        assert added.json()["issue_count"] == 2
        assert len(fixture["events"]) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"source_revision": 0},
        {"source_revision": 99},
    ],
)
async def test_stale_selection_rejects_before_provider_calls(
    authenticated_client, source_add_setup, changes
):
    fixture = source_add_setup
    response = await authenticated_client.post(
        "/api/v1/series", json={**fixture["body"], **changes}, headers=csrf(authenticated_client)
    )
    assert response.status_code == 409
    assert not fixture["calls"] and not list(fixture["root"].iterdir())


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "Injected"},
        {"comicvine_id": 999},
        {"external_id": "../8"},
        {"source_revision": True},
        {"issues": []},
        {"source": "locg"},
    ],
)
async def test_rejects_client_metadata_or_ambiguous_identity(
    authenticated_client, source_add_setup, changes
):
    fixture = source_add_setup
    response = await authenticated_client.post(
        "/api/v1/series", json={**fixture["body"], **changes}, headers=csrf(authenticated_client)
    )
    assert response.status_code == 422
    assert not fixture["calls"]


@pytest.mark.parametrize("output", [{}, {"create_series_json": True}])
async def test_failed_catalog_does_not_create_partial_library(
    authenticated_client, source_add_setup, sec_db, output
):
    fixture = source_add_setup
    fixture["responses"].append(httpx.Response(404))
    response = await authenticated_client.post(
        "/api/v1/series", json={**fixture["body"], **output}, headers=csrf(authenticated_client)
    )
    assert response.status_code == 409
    assert not fixture["events"] and not list(fixture["root"].iterdir())
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 0


async def test_add_requires_auth_and_csrf(
    authenticated_client, unauthenticated_client, source_add_setup
):
    fixture = source_add_setup
    assert (
        await unauthenticated_client.post("/api/v1/series", json=fixture["body"])
    ).status_code in {401, 403}
    assert (
        await authenticated_client.post("/api/v1/series", json=fixture["body"])
    ).status_code == 403
    assert not fixture["calls"]

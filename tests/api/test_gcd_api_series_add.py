"""GCD wire records reach the real preview/Add workflow without live network I/O."""

import os
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from pullbox.config import get_settings
from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.models import Issue, Series
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
from tests.api.test_gcd_import_preview import exercise_reviewed_import, review
from tests.api.test_metadata_sources_api import csrf, policy
from tests.unit.test_gcd_api_v2 import TOKEN, issue_row, series_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def gcd_add_setup(authenticated_client, sec_app, sec_db, monkeypatch, tmp_path):
    from pullbox.api.deps import get_settings_dep
    from pullbox.providers.metadata import sources

    # These catalogs share a credential, revision and series ID but supply different covers.
    settings = get_settings().model_copy(
        update={"metadata_gcd_api_v2_enabled": True, "data_dir": tmp_path}
    )
    sec_app.dependency_overrides[get_settings_dep] = lambda: settings
    monkeypatch.setattr("pullbox.api.v1.series.get_settings", lambda: settings)
    monkeypatch.setattr("pullbox.services.metadata_series_refresh.get_settings", lambda: settings)
    policies = await authenticated_client.get("/api/v1/metadata/sources")
    assert policies.status_code == 200
    current = next(row for row in policies.json() if row["source"] == "gcd_api_v2")
    saved = await authenticated_client.put(
        "/api/v1/metadata/sources/gcd_api_v2/production",
        json=policy(credential=TOKEN, revision=current["revision"]),
        headers={**csrf(authenticated_client), "X-GCD-Credential-Origin": "https://www.comics.org"},
    )
    assert saved.status_code == 200, saved.text
    root_path = tmp_path / "managed"
    root_path.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="GCD test", path=str(root_path), allow_managed_writes=True)
        session.add(root)
        session.add(SystemConfig(key="search_on_add_default", value="true"))
        await session.flush()
        root_id = root.id
    calls, records = [], [issue_row(), issue_row(765610, "2")]

    def handle(request):
        calls.append(request)
        assert request.url.host == "www.comics.org"
        assert request.headers["authorization"] == f"Token {TOKEN}"
        if request.url.path == "/api/v2/series/50494/":
            return httpx.Response(200, json=series_row())
        assert request.url.path == "/api/v2/issues/"
        assert request.url.params["variant_of"] == "false"
        return httpx.Response(200, json={"count": len(records), "next": None, "results": records})

    monkeypatch.setattr(
        sources,
        "GcdApiV2Source",
        lambda credential: GcdApiV2Source(
            credential, transport=httpx.MockTransport(handle), cooldown=ProviderCooldown()
        ),
    )

    async def no_legacy(_session):
        pytest.fail("GCD Add must not construct a ComicVine service")

    monkeypatch.setattr("pullbox.api.v1.series._build_series_service", no_legacy)
    return {
        "body": {
            "source": "gcd_api_v2",
            "external_id": "50494",
            "source_revision": saved.json()["revision"],
            "library_root_id": root_id,
        },
        "calls": calls,
        "records": records,
        "root": root_path,
    }


async def test_search_thumbnail_is_private_revision_scoped_and_not_a_catalog_value(
    authenticated_client, sec_app, gcd_add_setup, monkeypatch, caplog
):
    import io

    from PIL import Image

    from pullbox.api.deps import get_settings_dep

    fixture = gcd_add_setup
    ticket = "https://files1.comics.org/img/gcd/covers_by_id/753/w400/753511.jpg?verify=123-example"
    fixture["records"][:] = [{**issue_row(), "cover_url": ticket, "variant_of": None}]
    upstream, image = [], io.BytesIO()
    Image.new("RGB", (400, 600), "blue").save(image, format="JPEG", comment=b"not for the browser")

    def cdn(request):
        upstream.append(request)
        return httpx.Response(
            200, headers={"Content-Type": "image/jpeg"}, stream=httpx.ByteStream(image.getvalue())
        )

    monkeypatch.setattr(
        "pullbox.providers.metadata.gcd_thumbnail.cover_transport",
        lambda: httpx.MockTransport(cdn),
    )
    revision = fixture["body"]["source_revision"]
    path = "/api/v1/metadata/gcd/series/50494/thumbnail"
    assert (
        await authenticated_client.get(path, params={"revision": revision + 1})
    ).status_code == 409
    assert not fixture["calls"] and not upstream
    caplog.set_level("INFO", logger="httpx")
    for _ in range(2):
        response = await authenticated_client.get(path, params={"revision": revision})
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        assert b"verify=" not in response.content and b"not for the browser" not in response.content
        with Image.open(io.BytesIO(response.content)) as thumb:
            assert thumb.size == (160, 240)
    assert len(fixture["calls"]) == len(upstream) == 1
    assert dict(fixture["calls"][0].url.params) == {
        "series": "50494",
        "page_size": "1",
        "page": "1",
        "variant_of": "false",
    }
    assert str(upstream[0].url) == ticket
    assert "authorization" not in upstream[0].headers and "cookie" not in upstream[0].headers
    assert "123-example" not in caplog.text
    sec_app.dependency_overrides[get_settings_dep] = lambda: get_settings().model_copy(
        update={"metadata_gcd_api_v2_enabled": False}
    )
    assert (await authenticated_client.get(path, params={"revision": revision})).status_code == 404
    assert len(fixture["calls"]) == len(upstream) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"series": {"id": 111}},
        {"variant_of": 42},
        {"cover_url": None},
        {"cover_url": "https://example.test/not-gcd.jpeg"},
    ],
)
async def test_thumbnail_never_fetches_unrelated_or_missing_artwork(
    authenticated_client, gcd_add_setup, monkeypatch, fields
):
    row = {
        **issue_row(),
        "variant_of": None,
        "cover_url": "https://files1.comics.org/img/gcd/covers_by_id/1/w400/1.jpg?verify=123",
        **fields,
    }
    gcd_add_setup["records"][:] = [row]
    monkeypatch.setattr(
        "pullbox.providers.metadata.gcd_thumbnail.cover_transport",
        lambda: pytest.fail("No eligible cover"),
    )
    response = await authenticated_client.get(
        "/api/v1/metadata/gcd/series/50494/thumbnail",
        params={"revision": gcd_add_setup["body"]["source_revision"]},
    )
    assert response.status_code == 404
    assert len(gcd_add_setup["calls"]) == 1


async def test_real_gcd_shape_previews_and_adds_two_canonical_issues(
    authenticated_client,
    sec_db,
    gcd_add_setup,
):
    fixture = gcd_add_setup
    preview = await authenticated_client.post(
        "/api/v1/metadata/series/preview",
        json={key: value for key, value in fixture["body"].items() if key != "source_revision"},
        headers=csrf(authenticated_client),
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["series"]["data"]["title"] == "Badrock"
    assert preview.json()["issues"]["data"]["total"] == 2
    result = await authenticated_client.post(
        "/api/v1/series",
        json=fixture["body"],
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 201, result.text
    data = result.json()
    assert data["comicvine_id"] is None
    assert data["issue_count"] == data["wanted_count"] == 2
    assert data["issue_catalog_state"] == "complete"
    assert Path(data["path"]).is_dir()
    repeated = await authenticated_client.post(
        "/api/v1/series",
        json=fixture["body"],
        headers=csrf(authenticated_client),
    )
    assert repeated.status_code == 201 and repeated.json()["id"] == data["id"]
    fixture["calls"].clear()
    refreshed = await authenticated_client.post(
        f"/api/v1/series/{data['id']}/refresh", headers=csrf(authenticated_client)
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["issue_count"] == 2
    assert {request.url.path for request in fixture["calls"]} >= {
        "/api/v2/issues/",
        "/api/v2/series/50494/",
    }
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 1
        assert await session.scalar(select(func.count()).select_from(Issue)) == 2
        series_ids = list((await session.scalars(select(SeriesExternalIdentity))).all())
        issue_ids = list((await session.scalars(select(IssueExternalIdentity))).all())
        assert [(row.identity_namespace, row.external_id) for row in series_ids] == [
            ("gcd", "50494")
        ]
        assert {row.external_id for row in issue_ids} == {"765609", "765610"}
        assert all(row.identity_namespace == "gcd" for row in issue_ids)
    assert all(
        request.url.host == "www.comics.org"
        and request.headers["authorization"] == f"Token {TOKEN}"
        for request in fixture["calls"]
    )


async def test_wrong_gcd_parent_leaves_database_and_library_untouched(
    authenticated_client,
    sec_db,
    gcd_add_setup,
):
    fixture = gcd_add_setup
    fixture["records"][1]["series"] = {"id": 239118, "name": "Badrock"}
    result = await authenticated_client.post(
        "/api/v1/series",
        json=fixture["body"],
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409
    assert any(request.url.path == "/api/v2/issues/" for request in fixture["calls"])
    assert not list(fixture["root"].iterdir())
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
        assert await session.scalar(select(func.count()).select_from(Issue)) == 0


async def test_production_gcd_folder_review_to_import_and_rollback(
    authenticated_client, sec_db, gcd_add_setup, tmp_path, monkeypatch
):
    async with sec_db() as session:
        job = await review(
            session,
            tmp_path,
            root_id=gcd_add_setup["body"]["library_root_id"],
            series_id="50494",
            issue_id="765610",
            number="2",
        )
    await exercise_reviewed_import(
        authenticated_client,
        sec_db,
        monkeypatch,
        job,
        source="gcd_api_v2",
        title="Badrock",
        expected_issue="765610",
        catalog_size=2,
        calls=gcd_add_setup["calls"],
    )


async def test_exact_gcd_follow_up_add_recover_and_rollback(
    authenticated_client, sec_db, gcd_add_setup, tmp_path, monkeypatch
):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from pullbox.core.events import EventBus
    from pullbox.models.import_job import ImportedFile, ImportJob, ImportJobStatus
    from pullbox.models.library import LibraryFile
    from tests.ui.test_import_review_file_routes import token

    client = authenticated_client
    headers = csrf(client)
    fixture = gcd_add_setup
    async with sec_db() as session:
        service, job_id, group_id, file_id, root, comic, original = await review(
            session,
            tmp_path,
            root_id=fixture["body"]["library_root_id"],
            series_id="50494",
            issue_id="765610",
            number="2",
        )
        job = await session.get(ImportJob, job_id)
        job.status = ImportJobStatus.COMPLETED
        job.import_completed_at = datetime.now(UTC)
        await session.commit()
    monkeypatch.setattr("pullbox.api.v1.series.get_event_bus", EventBus)
    monkeypatch.setattr(
        "pullbox.composition.services.build_import_service", AsyncMock(return_value=service)
    )
    base = f"/import/{job_id}/series/{group_id}"
    choose_url = base + "/review-library?follow_up=true"
    chooser = await client.get(choose_url)
    assert chooser.status_code == 200 and "Preview GCD series" in chooser.text
    ctx = await client.get(base + "/identity-preview?follow_up=true")
    assert ctx.status_code == 200, ctx.text
    body = {key: ctx.json()[key] for key in ("source", "external_id", "library_root_id")}
    assert body == {"source": "gcd_api_v2", "external_id": "50494", "library_root_id": root}
    assert not fixture["calls"]
    preview = await client.post("/api/v1/metadata/series/preview", json=body, headers=headers)
    assert preview.status_code == 200 and preview.json()["series"]["data"]["title"] == "Badrock"
    added = await client.post(
        "/api/v1/series",
        json={**body, "source_revision": preview.json()["source_revision"]},
        headers=headers,
    )
    assert added.status_code == 201, added.text
    series_id = added.json()["id"]
    fixture["calls"].clear()
    owner = await client.get(choose_url + f"&library_series_id={series_id}")
    assert owner.status_code == 200 and "Use series" in owner.text
    selected = await client.post(
        choose_url,
        data={"token": token(owner.text), "library_series_id": series_id},
        headers=headers,
    )
    assert selected.status_code == 200, selected.text
    async with sec_db() as session:
        file = await session.get(ImportedFile, file_id)
        assert file.matched_issue_id is None and not file.include_in_import
        assert await session.scalar(select(LibraryFile.id)) is None
        issue_id = await session.scalar(
            select(IssueExternalIdentity.issue_id).where(
                IssueExternalIdentity.identity_namespace == "gcd",
                IssueExternalIdentity.external_id == "765610",
            )
        )
        before_status = (await session.get(Issue, issue_id)).status
    choices = await client.get(f"/import/{job_id}/files/{file_id}/assign-native?follow_up=true&q=2")
    assert choices.status_code == 200, choices.text
    recovered = await client.post(
        f"/api/v1/import/orphaned/{group_id}/recover",
        headers=headers,
        json={
            "decisions": [
                {
                    "imported_file_id": file_id,
                    "action": "assign",
                    "library_issue_id": issue_id,
                    "review_token": token(choices.text),
                }
            ]
        },
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["imported_count"] == 1 and recovered.json()["files_remaining"] == 0
    async with sec_db() as session:
        placed = (await session.scalars(select(LibraryFile))).one()
        managed = Path(placed.file_path)
        assert (
            placed.issue_id == issue_id
            and managed.is_relative_to(fixture["root"])
            and managed.is_file()
        )
        assert comic.read_bytes() == original
        assert await service.rollback_import(session, job_id)
        assert not managed.exists() and await session.scalar(select(LibraryFile.id)) is None
        assert await session.get(Series, series_id) is not None
        assert (await session.get(Issue, issue_id)).status == before_status
    assert comic.read_bytes() == original and not fixture["calls"]

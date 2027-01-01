"""API keys approve exact provider identities, never client-authored projections."""

import sys
from datetime import UTC, date, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.core.series_sidecar import render_series_sidecar
from pullbox.models import Issue, LibraryFile, Series, StoryArc
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.auth_service import AuthService
from tests.api.test_gcd_unnumbered_issue_link import conflicting_edition as conflicting_edition
from tests.api.test_gcd_unnumbered_issue_link import omnibus as omnibus
from tests.api.test_gcd_unnumbered_issue_link import paperback as paperback
from tests.api.test_issue_metadata_links import issue_target as issue_target
from tests.api.test_locg_links import target as target
from tests.api.test_series_metadata_links import link_target as link_target
from tests.api.test_source_arc_catalog_api import arc_command_setup as arc_command_setup
from tests.api.test_story_arc_unlink import _add, _members
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def api(sec_db, sec_user, unauthenticated_client):
    keys = {}
    async with sec_db.begin() as db:
        for name, scopes in (
            ("read", [ApiScope.READ]),
            ("editor", [ApiScope.READ, ApiScope.METADATA]),
            ("other", [ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY]),
            ("full", [ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY]),
        ):
            key, _ = await AuthService.generate_api_key(db, sec_user.id, name, scopes=scopes)
            keys[name] = {"X-API-Key": key}

    async def call(path, body=None, *, key="full", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST",
            "/api/v2" + path,
            headers=keys[key],
            json=body,
        )
        assert response.status_code == status, (path, response.text[:180])
        for word in (
            "/api/v1/",
            "review_key",
            "fingerprint",
            "file_name",
            "synthetic-token",
            "/kept/",
            "forged",
        ):
            assert word not in response.text
        return response.json()

    return call


def approve(review):
    return {"confirmation": review["confirmation"], "confirm_link": True}


def detach(review):
    return {"confirmation": review["confirmation"], "confirm_unlink": True}


async def test_scoped_capabilities_match_review_and_unlink_permissions(api, sec_app):
    base = "/api/v2/{kind}/{local_id}/provider-links"
    read = set((await api("/capabilities", key="read"))["operations"])
    edit = set((await api("/capabilities", key="editor"))["operations"])
    full = set((await api("/capabilities"))["operations"])
    unlink = base + "/unlink/confirm"
    assert "POST " + base + "/confirm" in edit - read
    assert "POST " + unlink in full - edit
    assert sec_app.openapi()["paths"][unlink]["post"]["x-required-scopes"] == [
        "read",
        "metadata:write",
        "library:write",
    ]


async def test_series_link_is_bound_to_record_key_and_action(api, link_target, sec_db, monkeypatch):
    from types import SimpleNamespace

    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row

    async def discover(self, query):
        assert [s.value for s in query.sources] == ["metron_api"]
        return SimpleNamespace(results=[row(query.sources[0])], sources=[])

    monkeypatch.setattr(MetadataSourceRegistry, "discover", discover)
    url = f"/series/{link_target}/provider-links"
    source = {"source": "metron_api"}
    assert source["source"] in [s["source"] for s in (await api(url, key="read"))["sources"]]
    search = {**source, "query": "Test"}
    await api(url + "/search", search, key="read", status=403)
    assert (await api(url + "/search", search))["results"][0]["external_id"] == "42"
    chosen = {**source, "external_id": "42"}
    await api(url + "/preview", chosen, key="read", status=403)
    preview = await api(url + "/preview", chosen, key="editor")
    assert preview["candidate"]["external_id"] == "42"
    body = approve(preview)
    confirm = url + "/confirm"
    await api(confirm, body, key="read", status=403)
    await api(confirm, body, key="other", status=409)
    await api(confirm, {**body, "confirm_link": False}, key="editor", status=422)
    await api(confirm, {**body, "external_id": "forged"}, key="editor", status=422)
    await api(confirm, {**body, "confirmation": "bad"}, key="editor", status=409)
    async with sec_db.begin() as db:
        assert not await db.scalar(select(SeriesExternalIdentity))
        series = Series(title="Another series", sort_title="another")
        db.add(series)
        await db.flush()
        other = series.id
    await api(f"/series/{other}/provider-links/confirm", body, key="editor", status=409)
    first = await api(confirm, body, key="editor")
    assert not first["replayed"] and not first["sync_queued"]
    assert (await api(confirm, body, key="editor"))["replayed"]
    assert (await api(url))["identities"][0]["external_id"] == "42"
    async with sec_db() as db:
        assert (await db.get(Series, link_target)).path == "/kept/original"
        assert not await db.scalar(select(Issue.id))


async def test_issue_preview_unlink_and_explicit_relink(api, issue_target, sec_db):
    url = f"/issues/{issue_target}/provider-links"
    chosen = {"source": "metron_api", "external_id": "123"}
    assert (await api(url, key="read"))["current"]["issue_number_text"] == "50-X"
    results = await api(url + "/candidates", {"source": "metron_api"})
    assert results["data"]["results"][0]["external_id"] == "123"
    review = await api(url + "/preview", chosen)
    assert review["candidate"]["series_external_id"] == "42"
    await api(url + "/unlink/confirm", detach(review), status=409)
    await api(url + "/confirm", approve(review))
    remove = {"namespace": "metron", "external_id": "123"}
    await api(url + "/unlink/preview", {**remove, "external_id": "999"}, status=409)
    preview = await api(url + "/unlink/preview", remove)
    assert not preview["requires_file_write"]
    body = detach(preview)
    confirm = url + "/unlink/confirm"
    await api(confirm, body, key="editor", status=403)
    await api(confirm, body, key="other", status=409)
    await api(confirm, {**body, "confirm_unlink": 1}, status=422)
    await api(confirm, {**body, "cleared": ["title"]}, status=422)
    assert (await api(confirm, body))["unlinked"]
    await api(confirm, body, status=409)
    await api(url + "/confirm", approve(review), status=409)
    async with sec_db() as db:
        assert not await db.scalar(select(IssueExternalIdentity))
        issue = await db.get(Issue, issue_target)
        assert issue.title == "My manual title" and issue.manual_skip
        assert await db.scalar(select(SeriesExternalIdentity.external_id)) == "42"
    await api(url + "/confirm", approve(await api(url + "/preview", chosen)))
    assert (await api(url))["identities"][0]["external_id"] == "123"


async def test_conflicting_gcd_edition_requires_separate_approval(api, conflicting_edition, sec_db):
    _, iid = conflicting_edition
    base = f"/issues/{iid}/provider-links"
    selected = {"source": "gcd_local", "external_id": "2610396"}
    check = await api(base + "/preview", selected)
    assert check["edition_conflict"]
    assert check["edition_comparison"]["library"]["store_date"] == "2021-11-30"
    error = await api(base + "/confirm", approve(check), status=409)
    assert error["error"]["code"] == "EDITION_REVIEW_REQUIRED"
    async with sec_db() as db:
        assert not await db.scalar(select(IssueExternalIdentity))
    result = await api(base + "/confirm", {**approve(check), "confirm_edition": True})
    assert not result["filled_fields"]
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).store_date == date(2021, 11, 30)
        assert await db.scalar(select(IssueExternalIdentity.external_id)) == "2610396"


async def test_metron_additions_and_expired_approval(api, link_target, sec_db, monkeypatch):
    from itsdangerous import TimestampSigner

    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row

    async def profile(self, source, external_id):
        result = row(source, external_id)
        result.cross_identities = [
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.SERIES, "500"),
            ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.SERIES, "601"),
        ]
        return MetadataFetch(status=SourceStatus.OK, data=result)

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    url = f"/series/{link_target}/provider-links"
    review = await api(url + "/preview", {"source": "metron_api", "external_id": "42"})
    assert {x["external_id"] for x in review["additional_links"]} == {"500", "601"}
    timer = TimestampSigner.get_timestamp
    with monkeypatch.context() as clock:
        clock.setattr(TimestampSigner, "get_timestamp", lambda self: timer(self) + 905)
        await api(url + "/confirm", approve(review), status=409)
    async with sec_db() as db:
        assert not await db.scalar(select(SeriesExternalIdentity))
    await api(url + "/confirm", approve(review))
    remove = {"namespace": "metron", "external_id": "42"}
    unlink = await api(url + "/unlink/preview", remove)
    assert {x["external_id"] for x in unlink["removed"]} == {"42", "500", "601"}
    await api(url + "/unlink/confirm", detach(unlink))
    await api(url + "/confirm", approve(review), status=409)
    async with sec_db() as db:
        assert not await db.scalar(select(SeriesExternalIdentity))


async def test_stale_series_match_cannot_override_an_edit(api, link_target, sec_db):
    url = f"/series/{link_target}/provider-links"
    preview = await api(url + "/preview", {"source": "metron_api", "external_id": "42"})
    async with sec_db.begin() as db:
        (await db.get(Series, link_target)).title = "Revised series"
    await api(url + "/confirm", approve(preview), status=409)
    async with sec_db() as db:
        assert not await db.scalar(select(SeriesExternalIdentity))


async def test_locg_cached_review_requires_exact_parent(api, target):
    from pullbox.providers.metadata.locg import IssueDetails

    reader, series, issue = target
    series = series.replace("/api/v1", "").replace("metadata-links", "provider-links")
    issue = issue.replace("/api/v1", "").replace("metadata-links", "provider-links")
    await api(series + "/locg/search", {"query": "Book"}, key="read", status=403)
    assert (await api(series + "/locg/search", {"query": "Book"}))["results"][0][
        "external_id"
    ] == "42"
    chosen = {"source": "locg", "query": "Book", "external_id": "42"}
    preview = await api(series + "/preview", chosen)
    await api(series + "/confirm", approve(preview))
    reader.catalog.assert_not_awaited()
    await api(issue + "/locg/candidates", {"parent_id": "43"}, status=409)
    reader.spacing_remaining = 18
    progress = await api(issue + "/locg/candidates", {"parent_id": "42"})
    assert progress["catalog_progress"]["next_page"] == 2
    assert progress["catalog_progress"]["wait_seconds"] == 18
    assert not progress["results"]
    results = await api(issue + "/locg/candidates", {"parent_id": "42", "page": 2})
    assert [r["external_id"] for r in results["results"]] == ["74"]
    match = {"source": "locg", "parent_id": "42", "external_id": "74"}
    await api(issue + "/preview", {**match, "external_id": "73"}, status=409)
    reader.issue_details.assert_not_awaited()
    reader.issue_details.return_value = IssueDetails(
        page_count=32, description="not part of this review"
    )
    details = {"parent_id": "42", "external_id": "74"}
    for _ in range(2):
        card = await api(issue + "/locg/details", details)
        assert card["page_count"] == 32 and "description" not in card
    reader.issue_details.assert_awaited_once()
    await api(issue + "/confirm", approve(await api(issue + "/preview", match)))
    assert (await api(issue))["identities"][0]["external_id"] == "74"
    reader.series.assert_awaited_once()


async def test_locg_edition_parent_is_not_an_unlink_target(api, target, sec_db):
    from pullbox.models.series import SeriesType
    from pullbox.providers.metadata.locg import Publication, PublicationPage

    reader, series_path, issue_path = target
    sid = int(series_path.split("/")[-2])
    iid = int(issue_path.split("/")[-2])
    async with sec_db.begin() as db:
        series = await db.get(Series, sid)
        series.series_type = SeriesType.OMNIBUS
        series.issue_count = 1
        (await db.get(Issue, iid)).issue_number_text = "1"
    reader.publications.return_value = PublicationPage(
        series_id=42,
        total=1,
        items=(Publication(id=74, title="Book Omnibus HC", slug="book-omnibus-hc", year=2010),),
    )
    base = f"/series/{sid}/provider-links"
    search = await api(base + "/locg/search", {"query": "Book"})
    assert search["results"][0]["edition_parent_id"] == "42"
    choice = {"query": "Book", "source": "locg", "edition_parent_id": "42", "external_id": "74"}
    review = await api(base + "/preview", choice)
    assert review["current"]["issue_id"] == iid
    await api(base + "/confirm", approve(review))
    identity = (await api(base))["identities"][0]
    assert identity["external_id"] == "42" and identity["edition_external_id"] == "74"
    assert identity["edition_issue_id"] == iid
    await api(base + "/unlink/preview", {"namespace": "locg", "external_id": "42"}, status=409)
    url = f"/issues/{iid}/provider-links/unlink"
    removal = await api(url + "/preview", {"namespace": "locg", "external_id": "74"})
    await api(url + "/confirm", detach(removal))
    assert not (await api(base))["identities"]
    reader.issue_details.assert_not_awaited()
    reader.catalog.assert_not_awaited()


async def test_arc_unlink_and_relink_retains_members(
    api, authenticated_client, arc_command_setup, sec_db
):
    aid = await _add(authenticated_client, arc_command_setup)
    base = f"/story-arcs/{aid}/provider-links"
    assert (await api(base, key="read"))["identities"][0]["external_id"] == "4"
    async with sec_db() as db:
        order = [(m.id, m.issue_id, m.sequence_number) for m in await _members(db, aid)]
    remove = {"namespace": "metron", "external_id": "4"}
    before = await api(base + "/unlink/preview", remove)
    assert before["detaches_catalog"] and before["chapters"] == 2
    async with sec_db.begin() as db:
        (await db.get(StoryArc, aid)).revision += 1
    await api(base + "/unlink/confirm", detach(before), status=409)
    await api(base + "/unlink/confirm", detach(await api(base + "/unlink/preview", remove)))
    assert not (await api(base))["identities"]
    search = await api(base + "/search", {"source": "metron_api", "query": "Native"})
    assert search["results"][0]["external_id"] == "4"
    pick = {"source": "metron_api", "external_id": "4"}
    check = await api(base + "/preview", pick)
    assert len(check["candidate"]["chapters"]) == 2
    await api(base + "/confirm", approve(check))
    assert (await api(base))["identities"][0]["external_id"] == "4"
    async with sec_db() as db:
        assert [(m.id, m.issue_id, m.sequence_number) for m in await _members(db, aid)] == order


@pytest.mark.parametrize("series", [False, True])
@pytest.mark.parametrize("stale", [False, True])
async def test_unlink_requires_explicit_file_consent(api, sec_db, tmp_path, series, stale):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        metadata = plan.target.binding.metadata
        folder = path.parent / "Example"
        folder.mkdir()
        comic = folder / path.name
        comic.write_bytes(staged.path.read_bytes())
        async with sec_db.begin() as db:
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_path = str(comic)
            file.file_size = comic.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(comic.stat().st_mtime, UTC)
        sidecar = folder / "series.json"
        sidecar.write_bytes(
            render_series_sidecar(
                plan.series, (), b'{"custom":"keep"}', updated_at=datetime.now(UTC)
            )
        )
        original = comic.read_bytes(), sidecar.read_bytes()
        record = (
            f"series/{metadata.series.local_id}"
            if series
            else f"issues/{metadata.issues[0].local_id}"
        )
        url = f"/{record}/provider-links/unlink"
        remove = {"namespace": "metron", "external_id": "12" if series else "42"}
        preview = await api(url + "/preview", remove)
        assert preview["requires_file_write"]
        assert preview["sidecar_count"] == int(series)
        body = detach(preview)
        error = await api(url + "/confirm", body, status=409)
        assert error["error"]["code"] == "FILE_CONFIRMATION_REQUIRED"
        approved = {**body, "confirm_write": True}
        await api(url + "/confirm", approved, key="editor", status=403)
        assert original == (comic.read_bytes(), sidecar.read_bytes())
        if stale:
            with ZipFile(comic, "a") as z:
                z.writestr("new.jpg", b"new")
            changed = comic.read_bytes()
            await api(url + "/confirm", approved, status=409)
            assert changed == comic.read_bytes() and sidecar.read_bytes() == original[1]
            async with sec_db() as db:
                assert await db.scalar(select(IssueExternalIdentity))
                assert await db.scalar(select(SeriesExternalIdentity))
            return
        await api(url + "/confirm", approved)
        assert original[0] != comic.read_bytes()
        with ZipFile(comic) as z:
            assert {"MetronInfo.xml", "ComicInfo.xml"} <= set(z.namelist())
        assert (sidecar.read_bytes() != original[1]) == series
        assert b"keep" in sidecar.read_bytes()
        async with sec_db() as db:
            assert not await db.scalar(select(IssueExternalIdentity))
            assert bool(await db.scalar(select(SeriesExternalIdentity))) != series

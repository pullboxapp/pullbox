"""Reviewed Story Arc unlinking must never rewrite the reading list or issue links."""

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pullbox.models import StoryArc, StoryArcExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.story_arc import IssueStoryArc
from pullbox.tasks.story_arc_metadata_task import _refresh_arc
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_source_arc_catalog_api import (
    BASE,
    decision,
    preview,
)
from tests.api.test_source_arc_catalog_api import (
    arc_command_setup as arc_command_setup,
)
from tests.api.test_source_arc_catalog_api import (
    sec_db as sec_db,
)

pytest_plugins = ["conftest_security"]


async def _add(client, fixture):
    snapshot = await preview(client, fixture)
    response = await client.post(BASE, json=decision(fixture, snapshot), headers=csrf(client))
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _proof(response):
    assert response.status_code == 200
    match = re.search(r'name="fingerprint" value="([a-f0-9]{64})"', response.text)
    assert match, response.text[:800]
    return {"fingerprint": match[1]}


async def _members(db, aid):
    return list(
        await db.scalars(
            select(IssueStoryArc)
            .where(IssueStoryArc.story_arc_id == aid)
            .order_by(IssueStoryArc.sequence_number)
        )
    )


async def test_review_unlink_catalog_then_manually_relink(
    authenticated_client, arc_command_setup, sec_db
):
    client, fixture = authenticated_client, arc_command_setup
    aid = await _add(client, fixture)
    base = f"/story-arcs/{aid}"
    url = base + "/unlink-provider/metron/4"
    calls = len(fixture["calls"])
    links = await client.get(base + "/provider-links")
    assert url in links.text and "Unlink Metron 4" in links.text
    review = await client.get(url)
    fields = _proof(review)
    assert "2 chapters" in review.text and "reading order" in review.text
    async with sec_db.begin() as db:
        arc = await db.get(StoryArc, aid)
        original = [(m.id, m.issue_id, m.sequence_number) for m in await _members(db, aid)]
        assert arc.diagnostics["provider_catalog"]
        arc.revision += 1
    stale = await client.post(url, data=fields, headers=csrf(client))
    assert stale.status_code == 200 and "changed" in stale.text
    fields = _proof(await client.get(url))
    response = await client.post(url, data=fields, headers=csrf(client))
    assert response.status_code == 204 and response.headers["HX-Refresh"] == "true"
    assert "changed" in (await client.post(url, data=fields, headers=csrf(client))).text
    assert len(fixture["calls"]) == calls
    async with sec_db() as db:
        arc = await db.get(StoryArc, aid)
        assert arc.name == "Native arc"
        assert not arc.diagnostics.get("provider_catalog")
        assert arc.diagnostics["catalog_detached"]
        assert not (await db.scalars(select(StoryArcExternalIdentity))).all()
        rows = await _members(db, aid)
        assert [(m.id, m.issue_id, m.sequence_number) for m in rows] == original
        assert all(not m.source_arc_id and not m.source_issue_id for m in rows)
    picker = await client.get(base + "/link-provider")
    assert "Search provider" in picker.text
    candidate = base + "/link-provider/metron_api/4"
    fields = _proof(await client.get(candidate))
    linked = await client.post(candidate, data=fields, headers=csrf(client))
    assert linked.status_code == 204
    async with sec_db() as db:
        assert (await db.scalars(select(StoryArcExternalIdentity.external_id))).one() == "4"
        assert [(m.id, m.issue_id, m.sequence_number) for m in await _members(db, aid)] == original


async def test_secondary_unlink_keeps_legacy_arc_then_allows_removing_legacy(
    authenticated_client, arc_command_setup, sec_db
):
    client = authenticated_client
    async with sec_db.begin() as db:
        arc = StoryArc(name="My title", comicvine_id=56465, description="My description")
        db.add(arc)
        await db.flush()
        aid = arc.id
    base = f"/story-arcs/{aid}"
    candidate = base + "/link-provider/metron_api/4"
    fields = _proof(await client.get(candidate))
    assert (await client.post(candidate, data=fields, headers=csrf(client))).status_code == 204
    for namespace, key in [("metron", "4"), ("comicvine", "56465")]:
        url = f"{base}/unlink-provider/{namespace}/{key}"
        fields = _proof(await client.get(url))
        assert (await client.post(url, data=fields, headers=csrf(client))).status_code == 204
        async with sec_db() as db:
            arc = await db.get(StoryArc, aid)
            assert not (await db.scalars(select(StoryArcExternalIdentity))).all()
            assert arc.comicvine_id == (56465 if namespace == "metron" else None)
            assert bool(arc.diagnostics.get("catalog_detached")) == (namespace == "comicvine")
            assert arc.description == "My description"


async def test_unlink_drops_only_owned_metadata_and_cached_arc(
    authenticated_client, arc_command_setup, sec_db, monkeypatch, tmp_path
):
    client = authenticated_client
    arc_command_setup["arc_links"] = {
        "desc": "Provider synopsis",
        "cv_id": 56465,
        "image": "https://static.metron.cloud/media/arc/test.jpg",
    }
    aid = await _add(client, arc_command_setup)
    base = f"/story-arcs/{aid}"
    url = base + "/unlink-provider/metron/4"
    editor = base + "/metadata-editor"
    initial = (await client.get(editor)).json()
    saved = await client.patch(
        editor,
        headers=csrf(client),
        json={
            "expected_revision": initial["revision"],
            "title": "My title",
            "publisher": "My publisher",
            "protection": {"publisher": True, "title": True},
        },
    )
    assert saved.status_code == 200

    async def covers(_db):
        return tmp_path

    monkeypatch.setattr("pullbox.services.cover_cache_service.resolve_covers_dir", covers)
    folder = tmp_path / "story_arcs" / str(aid)
    folder.mkdir(parents=True)
    artwork = folder / "story_arc.jpg"
    artwork.write_bytes(b"provider image")
    other = folder / "custom.jpg"
    other.write_bytes(b"unrelated")
    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        for operation, key in [
            ("story_arc_details", "4"),
            ("story_arc_issues", "4"),
            ("story_arc_details", "5"),
            ("issue_details", "4"),
        ]:
            db.add(
                Entry(
                    provider_name="metron_api",
                    cache_kind="source-read-v1",
                    cache_key=f"fixture-{operation}-{key}",
                    request={"operation": operation, "external_id": key},
                    fetched_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
    review = await client.get(url)
    assert "Description" in review.text and "Cover artwork" in review.text
    fields = _proof(review)
    assert (await client.post(url, data=fields)).status_code == 403
    assert artwork.is_file()
    artwork.write_bytes(b"another image")
    assert "changed" in (await client.post(url, data=fields, headers=csrf(client))).text
    assert artwork.read_bytes() == b"another image"
    linked = folder / "story_arc.webp"
    linked.symlink_to(other)
    assert "unsafe" in (await client.get(url)).text
    linked.unlink()
    fields = _proof(await client.get(url))
    assert (await client.post(url, data=fields, headers=csrf(client))).status_code == 204
    state = (await client.get(editor)).json()
    assert state["title"] == "My title" and state["publisher"] == "My publisher"
    assert set(state["protected_fields"]) == {"title", "publisher"}
    assert not state["description"]
    assert not artwork.exists() and other.read_bytes() == b"unrelated"
    assert "Review link" not in (await client.get(base + "/provider-links")).text
    async with sec_db() as db:
        assert set(
            await db.scalars(select(Entry.cache_key).where(Entry.cache_key.startswith("fixture-")))
        ) == {"fixture-issue_details-4", "fixture-story_arc_details-5"}


async def test_detaching_origin_never_promotes_another_provider(
    authenticated_client, arc_command_setup, sec_db
):
    client = authenticated_client
    aid = await _add(client, arc_command_setup)
    async with sec_db.begin() as db:
        arc = await db.get(StoryArc, aid)
        arc.comicvine_id = 56465
    base = f"/story-arcs/{aid}"
    url = base + "/unlink-provider/metron/4"
    assert 'name="fingerprint"' not in (await client.get(base + "/unlink-provider/metron/5")).text
    fields = _proof(await client.get(url))
    async with sec_db.begin() as db:
        (await _members(db, aid))[0].source_issue_title = "Changed independently"
    assert "changed" in (await client.post(url, data=fields, headers=csrf(client))).text
    fields = _proof(await client.get(url))
    assert (await client.post(url, data=fields, headers=csrf(client))).status_code == 204
    calls = len(arc_command_setup["calls"])
    assert await _refresh_arc(sec_db, aid) is None
    assert len(arc_command_setup["calls"]) == calls
    assert "Unlink Comic Vine 56465" in (await client.get(base + "/provider-links")).text
    assert (await client.get(base + "/catalog-refresh")).status_code == 200


async def test_unlink_refuses_unfinished_initial_copies(
    authenticated_client, arc_command_setup, sec_db
):
    client = authenticated_client
    aid = await _add(client, arc_command_setup)
    url = f"/story-arcs/{aid}/unlink-provider/metron/4"
    fields = _proof(await client.get(url))
    async with sec_db.begin() as db:
        arc = await db.get(StoryArc, aid)
        arc.diagnostics = {**arc.diagnostics, "catalog_initial_placements": {"pending": 1}}
    for response in (
        await client.get(url),
        await client.post(url, data=fields, headers=csrf(client)),
    ):
        assert "initial Story Arc file copies" in response.text
        assert 'name="fingerprint"' not in response.text
    async with sec_db() as db:
        assert (await db.scalars(select(StoryArcExternalIdentity.external_id))).one() == "4"

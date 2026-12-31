"""Real adapter, registry, snapshot and saver through authenticated commands."""

import asyncio
import re
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.core.provider_cooldown import ProviderCooldown
from pullbox.models import Issue, Series, StoryArc, StoryArcExternalIdentity
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import IssueIdentityEvent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.story_arc import IssueStoryArc
from pullbox.providers.metadata import sources
from tests.api.test_metadata_sources_api import csrf, policy
from tests.sqlite_schema import create_test_schema
from tests.unit.test_metron_source import envelope, issue_row, series_row

pytest_plugins = ["conftest_security"]
BASE = "/api/v1/metadata/story-arcs/catalog"


@pytest.fixture
async def sec_db(tmp_path_factory):
    # Cache/account sessions must not invalidate the request's shared StaticPool connection.
    path = tmp_path_factory.mktemp("arc-catalog-db") / "database.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            await create_test_schema(connection)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def arc_command_setup(authenticated_client, sec_db, monkeypatch, tmp_path):
    saved = await authenticated_client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-arc-command-token"),
        headers=csrf(authenticated_client),
    )
    assert saved.status_code == 200
    root_path = tmp_path / "comics"
    root_path.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Managed", path=str(root_path), allow_managed_writes=True)
        session.add_all([root, SystemConfig(key="search_on_add_default", value="true")])
        await session.flush()
        root_id = root.id
    fixture = {
        "selection": {"source": "metron_api", "external_id": "4", "source_revision": 1},
        "root_id": root_id,
        "root": root_path,
        "calls": [],
        "clients": [],
        "issues": [issue_row(100, "13a"), issue_row(101, "50-x")],
        "failure": None,
        "on_request": None,
        "searches": [],
        "arc_rows": [{"id": 4, "name": "Native arc"}],
    }

    async def handle(request):
        fixture["calls"].append(request)
        if fixture["on_request"] is not None:
            await fixture["on_request"]()
        if fixture["failure"] == request.url.path:
            return httpx.Response(429, headers={"Retry-After": "60"})
        headers = (
            {"Last-Modified": "Mon, 28 Sep 2026 10:00:00 GMT"} if fixture.get("conditional") else {}
        )
        if headers and request.headers.get("If-Modified-Since") == headers["Last-Modified"]:
            return httpx.Response(304)
        if request.url.path == "/api/arc/":
            page = int(request.url.params["page"])
            rows = fixture["arc_rows"]
            return httpx.Response(
                200,
                json=envelope(
                    rows[(page - 1) * 100 : page * 100],
                    count=len(rows),
                    next_url=str(request.url.copy_set_param("page", str(page + 1)))
                    if page * 100 < len(rows)
                    else None,
                ),
            )
        if request.url.path == "/api/arc/4/":
            return httpx.Response(
                200,
                json={"id": 4, "name": "Native arc", **fixture.get("arc_links", {})},
                headers=headers,
            )
        if request.url.path == "/api/arc/4/issue_list/":
            page = int(request.url.params["page"])
            rows = fixture["issues"]
            return httpx.Response(
                200,
                headers=headers,
                json=envelope(
                    rows[(page - 1) * 100 : page * 100],
                    count=len(rows),
                    next_url=f"https://metron.cloud/api/arc/4/issue_list/?page={page + 1}"
                    if page * 100 < len(rows)
                    else None,
                ),
            )
        if request.url.path in {"/api/issue/100/", "/api/issue/101/"}:
            identifier = int(request.url.path.split("/")[-2])
            return httpx.Response(
                200, json={**fixture["issues"][identifier - 100], "cv_id": identifier + 601}
            )
        assert request.url.path == "/api/series/8/", "Must not fetch whole parent catalogs"
        return httpx.Response(200, json={**series_row(8), "name": "Parent eight"}, headers=headers)

    adapter = sources.MetronSource

    def build(credential):
        result = adapter(
            credential,
            transport=httpx.MockTransport(handle),
            cooldown=ProviderCooldown(),
            minimum_interval=0,
        )
        fixture["clients"].append(result)
        return result

    monkeypatch.setattr(sources, "MetronSource", build)
    monkeypatch.setattr(
        "pullbox.tasks.story_arc_search_task.schedule_story_arc_search",
        fixture["searches"].append,
    )
    return fixture


async def preview(client, fixture):
    result = await client.post(BASE + "/preview", json=fixture["selection"], headers=csrf(client))
    assert result.status_code == 200, result.text
    return result.json()


async def test_arc_catalog_sessions_survive_peer_connection_invalidation(sec_db):
    async with sec_db() as reader, sec_db() as peer:
        assert await reader.scalar(select(func.count()).select_from(StoryArc)) == 0
        connection = await peer.connection()
        await connection.invalidate()
        await peer.rollback()
        assert await reader.scalar(select(func.count()).select_from(StoryArc)) == 0


async def test_arc_preview_recovers_one_local_admission_stall(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from pullbox.services import metadata_account_admission

    admission = metadata_account_admission.source_account_admission
    attempts = 0

    def guarded(session, *, gcd_api_enabled):
        gate = admission(session, gcd_api_enabled=gcd_api_enabled)
        begin = gate.factory.begin
        admit_once = gate._admit_once

        # Quota saves share the transaction factory but are not admission attempts.
        async def counted_admission(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            return await admit_once(*args, **kwargs)

        @asynccontextmanager
        async def stalled_once():
            async with begin() as account_session:
                if attempts == 1:
                    await asyncio.sleep(3)
                yield account_session

        monkeypatch.setattr(gate, "_admit_once", counted_admission)
        monkeypatch.setattr(gate.factory, "begin", stalled_once)
        return gate

    monkeypatch.setattr(metadata_account_admission, "source_account_admission", guarded)
    snapshot = await preview(authenticated_client, arc_command_setup)
    assert snapshot["arc"]["title"] == "Native arc"
    assert attempts == 4 and len(arc_command_setup["calls"]) == 3
    assert not arc_command_setup["searches"] and not list(arc_command_setup["root"].iterdir())
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(StoryArc)) == 0


async def test_catalog_add_revalidates_saved_response_through_real_adapter(
    authenticated_client, arc_command_setup
):
    fixture = arc_command_setup
    fixture["conditional"] = True
    snapshot = await preview(authenticated_client, fixture)
    assert len(fixture["calls"]) == 3
    result = await authenticated_client.post(
        BASE, json=decision(fixture, snapshot), headers=csrf(authenticated_client)
    )
    assert result.status_code == 201, result.text
    assert len(fixture["calls"]) == 6
    assert all(
        call.headers.get("If-Modified-Since") == "Mon, 28 Sep 2026 10:00:00 GMT"
        for call in fixture["calls"][3:]
    )


def decision(fixture, snapshot):
    return {
        **fixture["selection"],
        "fingerprint": snapshot["fingerprint"],
        "file_defaults_fingerprint": snapshot["file_defaults_fingerprint"],
        "library_root_id": fixture["root_id"],
        "ordered_issue_ids": ["101", "100"],
        "skipped_issue_ids": ["100"],
        "monitored": True,
    }


async def test_search_to_link_existing_arc_without_suggestion(
    authenticated_client, arc_command_setup, sec_db
):
    client, fixture = authenticated_client, arc_command_setup
    async with sec_db.begin() as db:
        arc = StoryArc(name="Existing reading order", comicvine_id=56465)
        db.add(arc)
        await db.flush()
        arc_id = arc.id
        db.add_all(
            [
                IssueStoryArc(
                    story_arc_id=arc_id,
                    sequence_number=seq,
                    source_ordinal=seq,
                    source_issue_id=key,
                )
                for seq, key in [(1, "101"), (2, "100")]
            ]
        )
    base = f"/story-arcs/{arc_id}/link-provider"
    headers = {**csrf(client), "HX-Request": "true", "HX-Target": "arc-provider-review-content"}
    picker = await client.get(base, headers=headers)
    assert picker.status_code == 200 and "Search provider" in picker.text
    search = await client.get(
        base, params={"source": "metron_api", "q": "Native arc"}, headers=headers
    )
    candidate = base + "/metron_api/4"
    assert candidate in search.text
    fixture["arc_links"] = {"cv_id": 999}
    blocked = await client.get(candidate, headers=headers)
    assert "different arc" in blocked.text and 'name="fingerprint"' not in blocked.text
    fixture["arc_links"] = {"cv_id": 56465}
    reviewed = await client.get(candidate, headers=headers)
    assert "2 listed chapters" in reviewed.text and "Native arc" in reviewed.text
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]+)"', reviewed.text))
    async with sec_db() as db:
        assert not (await db.scalars(select(StoryArcExternalIdentity))).all()
    stale = await client.post(candidate, data={**fields, "fingerprint": "0" * 64}, headers=headers)
    assert "review" in stale.text.lower() and stale.status_code == 200
    async with sec_db() as db:
        assert not (await db.scalars(select(StoryArcExternalIdentity))).all()
    saved = await client.post(candidate, data=fields, headers=headers)
    assert saved.status_code == 204 and saved.headers["HX-Trigger"] == "arc-provider-linked"
    async with sec_db() as db:
        binding = (await db.scalars(select(StoryArcExternalIdentity))).one()
        assert (binding.source, binding.external_id, binding.story_arc_id) == (
            "metron",
            "4",
            arc_id,
        )
        assert (await db.get(StoryArc, arc_id)).comicvine_id == 56465
        assert list(
            await db.scalars(
                select(IssueStoryArc.source_issue_id)
                .where(IssueStoryArc.story_arc_id == arc_id)
                .order_by(IssueStoryArc.sequence_number)
            )
        ) == ["101", "100"]
        assert not (await db.scalars(select(Issue))).all()
    assert not fixture["searches"] and not list(fixture["root"].iterdir())
    after = await client.get(base, headers=headers)
    assert "No other enabled provider" in after.text
    async with sec_db.begin() as db:
        await db.execute(
            update(StoryArcExternalIdentity)
            .where(
                StoryArcExternalIdentity.story_arc_id == arc_id,
                StoryArcExternalIdentity.source == "metron",
            )
            .values(verification_state="stale")
        )
    panel = await client.get(f"/story-arcs/{arc_id}/provider-links")
    assert "Metron 4" in panel.text and "Needs review" in panel.text
    assert 'href="https://comicvine.gamespot.com/story-arc/4045-56465/"' in panel.text
    assert 'href="https://metron.cloud/' not in panel.text
    blocked = await client.get(candidate, headers=headers)
    assert 'name="fingerprint"' not in blocked.text


async def test_arc_link_suggestion_is_not_a_verified_refresh_source(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    fixture = arc_command_setup
    page = "https://metron.cloud/arc/native-arc/"
    fixture["arc_links"] = {"cv_id": 56465, "resource_url": page}
    snapshot = await preview(authenticated_client, fixture)
    added = await authenticated_client.post(
        BASE, json=decision(fixture, snapshot), headers=csrf(authenticated_client)
    )
    assert added.status_code == 201
    url = f"/story-arcs/{added.json()['id']}/provider-links"
    panel = await authenticated_client.get(url)
    assert panel.status_code == 200
    assert "Comic Vine" in panel.text and "56465" in panel.text and "Review link" in panel.text
    assert "Metron" in panel.text and "Linked" in panel.text
    assert f'href="{page}"' in panel.text
    assert 'target="_blank"' in panel.text and 'rel="noopener noreferrer"' in panel.text
    assert 'href="https://comicvine.gamespot.com/' not in panel.text
    async with sec_db() as session:
        assert (await session.scalars(select(StoryArcExternalIdentity.source))).all() == ["metron"]

    async with sec_db.begin() as session:
        session.add(SystemConfig(key="comicvine_api_key", value="synthetic"))
        session.add(
            MetadataSourceConfig(source="comicvine_api", enabled=True, priority=1, revision=1)
        )

    async def unexpected_fetch(*args, **kwargs):
        pytest.fail("A known crosswalk disagreement should be blocked before reading chapters")

    monkeypatch.setattr(
        "pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", unexpected_fetch
    )
    wrong = await authenticated_client.get(
        f"/story-arcs/{added.json()['id']}/link-provider/comicvine_api/123"
    )
    assert "different provider ID" in wrong.text and 'name="fingerprint"' not in wrong.text


async def test_review_link_then_compare_and_apply_only_verified_order(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.schemas.metadata_sources import (
        ProviderIssueRead,
        ProviderSeriesRead,
        ProviderStoryArcRead,
        SourceStatus,
    )
    from pullbox.services import story_arc_linked_sources as links
    from pullbox.services.metadata_arc_catalog import (
        StoryArcSourceError,
        project_source_arc_catalog,
    )
    from pullbox.services.story_arc_catalog_types import (
        SourceArcCatalogEvidence,
    )

    client, fixture = authenticated_client, arc_command_setup
    fixture["arc_links"] = {"cv_id": 56465}
    headers = csrf(client)
    created = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = created.json()["id"]
    base = f"/story-arcs/{arc_id}"
    async with sec_db.begin() as db:
        db.add(SystemConfig(key="comicvine_api_key", value="synthetic"))
        db.add(MetadataSourceConfig(source="comicvine_api", enabled=True, priority=1, revision=1))
    cv = {"source": "comicvine_api", "identity_namespace": "comicvine"}
    evidence = SourceArcCatalogEvidence(
        ProviderStoryArcRead(
            **cv,
            external_id="56465",
            title="Verified arc",
            declared_issue_count=2,
            membership_complete=True,
            issue_external_ids=["701", "702"],
        ),
        tuple(
            ProviderIssueRead(
                **cv, external_id=key, issue_number_text=num, series_external_id="9008"
            )
            for key, num in [("701", "13a"), ("702", "50-x")]
        ),
        (ProviderSeriesRead(**cv, external_id="9008", title="Verified parent"),),
    )
    original_fetch = links.fetch_current_arc_catalog
    calls = []
    unavailable = True

    async def fetch(session, option, **kwargs):
        calls.append(option.source)
        if option.source is not MetadataSource.COMICVINE_API:
            return await original_fetch(session, option, **kwargs)
        await session.rollback()
        if unavailable:
            raise StoryArcSourceError(SourceStatus.RATE_LIMITED, 90)
        return project_source_arc_catalog(evidence, option.source_revision)

    monkeypatch.setattr(links, "fetch_current_arc_catalog", fetch)
    panel = await client.get(base + "/provider-links")
    url = re.search(r'hx-get="([^"]+/provider-links/\d+)"', panel.text)[1]
    modal = {**headers, "HX-Request": "true", "HX-Target": "arc-provider-review-content"}
    limited = await client.get(url, headers=modal)
    assert "in about 2 min" in limited.text and "Review again" in limited.text
    assert "<html" not in limited.text and 'class="modal-footer' in limited.text
    assert 'name="catalog_fingerprint"' not in limited.text
    unavailable = False
    link = await client.get(url, headers=modal)
    assert "2 listed chapters" in link.text and "Verified arc" in link.text
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]+)"', link.text))
    stale = await client.post(url, data={**fields, "catalog_fingerprint": "0" * 64}, headers=modal)
    assert "Nothing was changed" in stale.text
    assert "<html" not in stale.text and 'name="fingerprint"' not in stale.text
    confirmed = await client.post(url, data=fields, headers=modal, follow_redirects=False)
    assert confirmed.status_code == 204 and confirmed.headers["HX-Trigger"] == "arc-provider-linked"
    assert "HX-Redirect" not in confirmed.headers

    async def positions():
        async with sec_db() as db:
            return list(
                await db.scalars(
                    select(IssueStoryArc.source_issue_id)
                    .where(IssueStoryArc.story_arc_id == arc_id)
                    .order_by(IssueStoryArc.sequence_number)
                )
            )

    assert await positions() == ["101", "100"]
    calls.clear()
    checked = await client.get(
        base + "/catalog-refresh",
        headers={**headers, "HX-Request": "true", "HX-Target": "arc-chapter-review-content"},
    )
    assert "<html" not in checked.text and 'class="modal-footer' in checked.text
    assert 'name="confirm_refresh"' not in checked.text
    assert "Save reviewed changes" not in checked.text
    assert "All 2 chapters match" in checked.text and calls == [MetadataSource.COMICVINE_API]
    standalone = await client.get(base + "/publication-order?source=comicvine_api")
    assert "<html" in standalone.text and "Apply ComicVine API order" in standalone.text
    order_modal = {**modal, "HX-Target": "arc-order-review-content"}
    order = await client.get(base + "/publication-order?source=comicvine_api", headers=order_modal)
    assert "Compare order from" in order.text and "Proposed" in order.text
    assert "<html" not in order.text
    assert f'hx-get="{base}/publication-order?source=metron_api"' in order.text
    assert "Apply ComicVine API order" in order.text.split("<footer", 1)[1]
    proof = re.search(r'name="fingerprint" value="([^"]+)"', order.text)[1]
    denied = await client.post(
        base + "/linked-order/comicvine_api", data={"fingerprint": "0" * 64}, headers=order_modal
    )
    assert "comparison changed" in denied.text and await positions() == ["101", "100"]
    assert "<html" not in denied.text and "Apply ComicVine API order" not in denied.text
    done = await client.post(
        base + "/linked-order/comicvine_api",
        data={"fingerprint": proof},
        headers=headers,
        follow_redirects=False,
    )
    assert done.status_code == 303 and await positions() == ["100", "101"]
    unavailable = True
    calls.clear()
    fallback = await client.get(base + "/catalog-refresh")
    assert fallback.status_code == 200 and calls == [
        MetadataSource.COMICVINE_API,
        MetadataSource.METRON_API,
    ]
    async with sec_db.begin() as db:
        from pullbox.tasks.story_arc_metadata_task import _registry, _targets

        arc = await db.get(StoryArc, arc_id)
        targets = await _targets(db, arc, await _registry(db))
        assert [t.source for t in targets] == [MetadataSource.METRON_API]
        await db.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == "metron_api")
            .values(domain_priorities={"story_arcs": 0})
        )
    calls.clear()
    preferred = await client.get(base + "/catalog-refresh")
    assert preferred.status_code == 200 and calls == [MetadataSource.METRON_API]
    assert not list(fixture["root"].iterdir())


async def test_complete_native_arc_review_add_and_duplicate_keep_one_graph(
    authenticated_client, arc_command_setup, sec_db
):
    fixture = arc_command_setup
    snapshot = await preview(authenticated_client, fixture)
    assert snapshot["source"] == "metron_api" and snapshot["source_revision"] == 1
    assert snapshot["arc"]["title"] == "Native arc"
    assert [row["issue_number_text"] for row in snapshot["issues"]] == ["13a", "50-x"]
    assert snapshot["series"][0]["cross_identities"]
    assert snapshot["order_basis"] == "metron_publication_order"
    assert snapshot["file_summary"] == "No separate folder"
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(StoryArc)) == 0
    body = decision(fixture, snapshot)
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 201, result.text
    arc_id = result.json()["id"]
    assert result.json()["membership_count"] == 2 and result.json()["comicvine_id"] is None
    assert fixture["searches"] == [arc_id]
    async with sec_db() as session:
        arc = await session.get(StoryArc, arc_id)
        assert arc.diagnostics["provider_catalog"]["snapshot"]["source_evidence"]
        assert (await session.scalar(select(StoryArcExternalIdentity))).source == "metron"
        rows = list(
            await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
        )
        assert [(r.source_issue_id, r.resolution_state.value) for r in rows] == [
            ("101", "resolved"),
            ("100", "skipped"),
        ]
    again = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert again.status_code == 409
    assert fixture["searches"] == [arc_id] and not list(fixture["root"].iterdir())
    assert {r.url.path for r in fixture["calls"]} == {
        "/api/arc/4/",
        "/api/arc/4/issue_list/",
        "/api/series/8/",
    }
    assert all(client.client.is_closed for client in fixture["clients"])
    assert "synthetic-arc-command-token" not in result.text


async def test_publication_order_preview_is_explicit_offline_and_revision_bound(
    authenticated_client, arc_command_setup, sec_db
):
    import re

    client, fixture = authenticated_client, arc_command_setup
    fixture["issues"][0]["store_date"] = "2023-12-20"
    fixture["issues"][1]["store_date"] = "2023-12-06"
    snapshot = await preview(client, fixture)
    assert [row["external_id"] for row in snapshot["issues"]] == ["101", "100"]
    new_page = await client.get("/story-arcs/catalog/metron_api/4")
    assert "Metron publication order" in new_page.text
    body = {**decision(fixture, snapshot), "ordered_issue_ids": ["100", "101"]}
    result = await client.post(BASE, json=body, headers=csrf(client))
    assert result.status_code == 201
    arc_id = result.json()["id"]
    url = f"/story-arcs/{arc_id}/publication-order"
    calls = len(fixture["calls"])

    async def state():
        async with sec_db() as db:
            return [
                tuple(row)
                for row in await db.execute(
                    select(
                        IssueStoryArc.source_issue_id,
                        IssueStoryArc.source_ordinal,
                        IssueStoryArc.issue_id,
                        IssueStoryArc.resolution_state,
                        IssueStoryArc.sync_eligible,
                    )
                    .where(IssueStoryArc.story_arc_id == arc_id)
                    .order_by(IssueStoryArc.sequence_number)
                )
            ]

    before = await state()
    assert [row[:2] for row in before] == [("100", 1), ("101", 2)]
    page = await client.get(url)
    assert "Apply publication order" in page.text
    assert await state() == before
    form = {
        field: re.search(rf'name="{field}" value="([^"]+)"', page.text)[1]
        for field in ("revision", "fingerprint")
    }
    stale = await client.post(
        url, data={**form, "fingerprint": "0" * 64}, headers=csrf(client), follow_redirects=False
    )
    assert stale.status_code in (303, 409) and await state() == before
    # A placement created after preview must also prevent applying that preview.
    from pullbox.models.story_arc import (
        StoryArcPlacement,
        StoryArcPlacementMode,
        StoryArcPlacementOwnership,
    )

    async with sec_db.begin() as db:
        member_id = await db.scalar(
            select(IssueStoryArc.id).where(IssueStoryArc.story_arc_id == arc_id).limit(1)
        )
        placement = StoryArcPlacement(
            issue_story_arc_id=member_id,
            mode=StoryArcPlacementMode.COPY,
            ownership=StoryArcPlacementOwnership.MANAGED,
            placement_path="/synthetic/copy.cbz",
        )
        db.add(placement)
    guarded = await client.post(url, data=form, headers=csrf(client), follow_redirects=True)
    assert "Use the reading-order arrows" in guarded.text
    assert "Apply publication order" not in guarded.text and await state() == before
    async with sec_db.begin() as db:
        await db.delete(await db.get(StoryArcPlacement, placement.id))
    saved = await client.post(url, data=form, headers=csrf(client), follow_redirects=False)
    assert saved.status_code == 303 and await state() == before[::-1]
    assert "already in Metron publication order" in (await client.get(url)).text
    assert len(fixture["calls"]) == calls


@pytest.mark.parametrize(
    "change", ["order", "skip", "fingerprint", "defaults", "source", "foreign"]
)
async def test_changed_or_unsafe_decision_never_partially_adds(
    authenticated_client, arc_command_setup, sec_db, change
):
    fixture = arc_command_setup
    body = decision(fixture, await preview(authenticated_client, fixture))
    if change == "order":
        body["ordered_issue_ids"] = ["100", "100"]
    elif change == "skip":
        body["skipped_issue_ids"] = ["999"]
    elif change == "fingerprint":
        fixture["issues"][0]["title"] = "Changed since preview"
    elif change == "defaults":
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="story_arc_files_reading_order_width", value="4"))
    elif change == "foreign":
        async with sec_db.begin() as session:
            session.add(Series(title="Already here", sort_title="Already here", comicvine_id=9008))
    else:
        async with sec_db.begin() as session:
            await session.execute(update(MetadataSourceConfig).values(revision=2))
    fixture["calls"].clear()
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 409, result.text
    assert not fixture["searches"] and not list(fixture["root"].iterdir())
    if change == "source":
        assert not fixture["calls"]
    async with sec_db() as session:
        for model in (StoryArc, Issue, IssueIdentityEvent):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("operation", ["preview", "add"])
async def test_source_failure_is_safe_and_retryable(
    authenticated_client, arc_command_setup, operation
):
    fixture = arc_command_setup
    body = (
        fixture["selection"]
        if operation == "preview"
        else decision(fixture, await preview(authenticated_client, fixture))
    )
    fixture["failure"] = "/api/series/8/"
    result = await authenticated_client.post(
        BASE + ("/preview" if operation == "preview" else ""),
        json=body,
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409 and result.headers["Retry-After"] == "60"
    assert result.json()["detail"]["source_status"] == "rate_limited"
    assert "synthetic-arc-command-token" not in result.text
    assert not fixture["searches"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("title", "injected"),
        ("issues", []),
        ("source_revision", True),
        ("source", "locg"),
        ("external_id", "../4"),
        ("library_root_id", True),
    ],
)
async def test_command_rejects_forged_metadata(
    authenticated_client, arc_command_setup, field, value
):
    fixture = arc_command_setup
    body = decision(fixture, {"fingerprint": "a" * 64, "file_defaults_fingerprint": "b" * 64})
    body[field] = value
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 422 and not fixture["calls"]


async def test_catalog_commands_require_auth_and_csrf(
    authenticated_client, unauthenticated_client, arc_command_setup
):
    fixture = arc_command_setup
    body = decision(fixture, {"fingerprint": "a" * 64, "file_defaults_fingerprint": "b" * 64})
    for path, payload in ((BASE, body), (BASE + "/preview", fixture["selection"])):
        assert (await unauthenticated_client.post(path, json=payload)).status_code in {401, 403}
        assert (await authenticated_client.post(path, json=payload)).status_code == 403
    assert not fixture["calls"]


async def test_native_refresh_preserves_decisions_and_reports_membership_delta(
    authenticated_client, arc_command_setup, sec_db
):
    fixture = arc_command_setup
    body = decision(fixture, await preview(authenticated_client, fixture))
    added = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    arc_id = added.json()["id"]
    fixture["issues"] = [issue_row(101, "50-x"), issue_row(102, "50-o")]
    reviewed = await authenticated_client.post(
        f"{BASE}/{arc_id}/preview", json=fixture["selection"], headers=csrf(authenticated_client)
    )
    assert reviewed.status_code == 200, reviewed.text
    snapshot = reviewed.json()
    assert snapshot["changes"] == {
        "revision": added.json()["revision"],
        "added_issue_ids": ["102"],
        "removed_issue_ids": ["100"],
    }
    assert snapshot["file_defaults_fingerprint"] is None
    refresh = {
        **fixture["selection"],
        "fingerprint": snapshot["fingerprint"],
        "expected_revision": snapshot["changes"]["revision"],
    }
    result = await authenticated_client.post(
        f"{BASE}/{arc_id}", json=refresh, headers=csrf(authenticated_client)
    )
    assert result.status_code == 200 and result.json()["membership_count"] == 3
    assert result.json()["revision"] > added.json()["revision"]
    async with sec_db() as session:
        rows = list(
            await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
        )
        assert [row.source_issue_id for row in rows] == ["101", "100", "102"]
        assert rows[1].resolution_state.value == "skipped"
        assert rows[2].evidence["catalog_review_required"] and not rows[2].sync_eligible
        from pullbox.models.metadata_identity import StoryArcProviderObservation

        saved = (await session.scalars(select(StoryArcProviderObservation))).one()
        assert saved.source == "metron_api" and saved.values_json["external_id"] == "4"
        assert not {"issue_external_ids", "resource_url", "image_url"} & saved.values_json.keys()
    replay = await authenticated_client.post(
        f"{BASE}/{arc_id}", json=refresh, headers=csrf(authenticated_client)
    )
    assert replay.status_code == 409
    assert fixture["searches"] == [arc_id, arc_id]


async def test_editor_overrides_survive_provider_refresh_without_locking_chapters(
    authenticated_client, unauthenticated_client, arc_command_setup
):
    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    fixture["arc_links"] = {"desc": "Original description"}
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    assert added.status_code == 201, added.text
    arc_id = added.json()["id"]
    url = f"/story-arcs/{arc_id}/metadata-editor"
    state = await client.get(url)
    assert state.status_code == 200, state.text
    rev = state.json()["revision"]
    assert not state.json()["protected_fields"]
    body = {
        "expected_revision": rev,
        "title": "My arc",
        "description": "",
        "publisher": "My imprint",
        "protection": {"title": True, "description": True, "publisher": True},
    }
    assert (await unauthenticated_client.patch(url, json=body)).status_code in (401, 403)
    assert (await client.patch(url, json=body)).status_code == 403
    for invalid in ({"title": " "}, {"publisher": "x" * 256}, {"memberships": []}):
        assert (
            await client.patch(url, json={**body, **invalid}, headers=headers)
        ).status_code == 422
    calls = len(fixture["calls"])
    saved = await client.patch(url, json=body, headers=headers)
    assert saved.status_code == 200, saved.text
    assert set(saved.json()["protected_fields"]) == {"title", "description", "publisher"}
    assert (await client.patch(url, json=body, headers=headers)).status_code == 409
    assert len(fixture["calls"]) == calls
    fixture["arc_links"] = {"name": "Changed by provider", "desc": "Provider replacement"}
    fixture["issues"].append(issue_row(102, "50-o"))
    reviewed = await client.post(
        f"{BASE}/{arc_id}/preview", json=fixture["selection"], headers=headers
    )
    snapshot = reviewed.json()
    refreshed = await client.post(
        f"{BASE}/{arc_id}",
        headers=headers,
        json={
            **fixture["selection"],
            "fingerprint": snapshot["fingerprint"],
            "expected_revision": snapshot["changes"]["revision"],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["membership_count"] == 3
    after = (await client.get(url)).json()
    assert (after["title"], after["description"], after["publisher"]) == (
        "My arc",
        None,
        "My imprint",
    )
    assert after["protected_fields"] == saved.json()["protected_fields"]
    assert (
        await client.patch(
            f"/api/v1/story-arcs/{arc_id}",
            json={"expected_revision": after["revision"], "name": "Legacy edit"},
            headers=headers,
        )
    ).status_code == 403


async def test_arc_editor_explicit_locks_preserve_other_overrides_and_release_on_refresh(
    authenticated_client, arc_command_setup
):
    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = added.json()["id"]
    url = f"/story-arcs/{arc_id}/metadata-editor"
    before = (await client.get(url)).json()
    assert before["source_labels"]["title"] == "Metron"
    original = {"expected_revision": before["revision"]}
    for invalid in ({"chapters": True}, {"title": "false"}):
        assert (
            await client.patch(url, json={**original, "protection": invalid}, headers=headers)
        ).status_code == 422
    locked = await client.patch(
        url,
        json={**original, "protection": {"description": True, "title": True}},
        headers=headers,
    )
    assert locked.status_code == 200, locked.text
    assert locked.json()["revision"] == before["revision"] + 1
    assert locked.json()["protected_fields"] == ["title", "description"]
    assert locked.json()["source_labels"]["description"] is None
    body = {"expected_revision": locked.json()["revision"]}
    assert (
        await client.patch(url, json={**body, "title": "Oops"}, headers=headers)
    ).status_code == 409
    saved = await client.patch(url, json={**body, "publisher": "Imprint"}, headers=headers)
    assert saved.json()["protected_fields"] == ["title", "description"]
    assert saved.json()["source_labels"]["publisher"] == "Custom"
    assert saved.json()["title"] == before["title"]
    unlocked = await client.patch(
        url,
        json={"expected_revision": saved.json()["revision"], "protection": {"title": False}},
        headers=headers,
    )
    assert unlocked.json()["protected_fields"] == ["description"]
    assert unlocked.json()["title"] == before["title"]
    edited = await client.patch(
        url,
        json={"expected_revision": unlocked.json()["revision"], "title": "Temporary"},
        headers=headers,
    )
    assert edited.json()["protected_fields"] == ["description"]
    fixture["arc_links"] = {"name": "Provider title", "desc": "Provider description"}
    review = (
        await client.post(f"{BASE}/{arc_id}/preview", json=fixture["selection"], headers=headers)
    ).json()
    refreshed = await client.post(
        f"{BASE}/{arc_id}",
        headers=headers,
        json={
            **fixture["selection"],
            "fingerprint": review["fingerprint"],
            "expected_revision": review["changes"]["revision"],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    after = (await client.get(url)).json()
    assert after["title"] == "Provider title"
    assert not after["description"]
    assert after["protected_fields"] == ["description"]


async def expire_arc_details(sec_db):
    from datetime import UTC, datetime, timedelta

    from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry

    async with sec_db.begin() as db:
        await db.execute(
            update(Entry)
            .where(
                Entry.cache_kind == "source-read-v1",
                Entry.request["operation"].as_string() == "story_arc_details",
            )
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_arc_editor_compares_verified_details_only_on_request(
    authenticated_client, arc_command_setup, sec_db
):
    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    fixture["arc_links"] = {"cv_id": 7002}
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    url = f"/story-arcs/{added.json()['id']}/metadata-editor"
    before = (await client.get(url)).json()
    fixture["calls"].clear()
    local = await client.get(url + "/sources")
    assert local.status_code == 200, local.text
    assert local.json()["can_fetch"]
    assert [row["source"] for row in local.json()["sources"]] == ["metron_api"]
    assert local.json()["sources"][0]["values"]["title"] == "Native arc"
    assert (await client.post(url + "/sources", json={})).status_code == 403
    assert not fixture["calls"]
    fixture["arc_links"] = {"name": "New title"}
    warm = await client.post(url + "/sources", json={}, headers=headers)
    assert warm.json()["sources"][0]["values"]["title"] == "Native arc"
    assert warm.json()["sources"][0]["checked_at"] == local.json()["sources"][0]["checked_at"]
    assert not fixture["calls"]
    await expire_arc_details(sec_db)
    result = await client.post(url + "/sources", json={}, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["sources"][0]["values"] == {"title": "New title"}
    assert (await client.get(url)).json() == before
    cached = (await client.get(url + "/sources")).json()
    assert cached["sources"][0]["values"]["title"] == "New title"
    assert [call.url.path for call in fixture["calls"]] == ["/api/arc/4/"]
    row = cached["sources"][0]
    saved = await client.patch(
        url,
        json={
            "expected_revision": before["revision"],
            "title": row["values"]["title"],
            "protection": {"title": True},
            "selections": {"title": {"source": row["source"], "proof": row["proofs"]["title"]}},
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert (await client.get(url)).json()["source_labels"]["title"] == "Metron"
    assert len(fixture["calls"]) == 1


async def test_arc_comparison_survives_cache_loss_never_refreshes_from_old_values(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from sqlalchemy import delete

    from pullbox.models.metadata_identity import StoryArcProviderObservation
    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = added.json()["id"]
    editor = f"/story-arcs/{arc_id}/metadata-editor"
    before = (await client.get(editor)).json()
    fixture["arc_links"] = {"name": "A different title", "desc": "Provider description"}
    await expire_arc_details(sec_db)
    url = editor + "/sources"
    first = (await client.post(url, json={}, headers=headers)).json()["sources"][0]
    assert first["values"]["title"] == "A different title"
    async with sec_db.begin() as db:
        saved = (await db.scalars(select(StoryArcProviderObservation))).one()
        assert not {"issue_external_ids", "resource_url", "image_url"} & saved.values_json.keys()
        await db.execute(delete(MetadataProviderCacheEntry))
    calls = []

    async def down(self, source, external_id):
        calls.append(external_id)
        return MetadataFetch(status=SourceStatus.TIMEOUT)

    monkeypatch.setattr(MetadataSourceRegistry, "story_arc", down)
    opened = (await client.get(url)).json()["sources"][0]
    assert opened["values"] == first["values"] and not calls
    failed = (await client.post(url, json={}, headers=headers)).json()["sources"][0]
    assert failed["status"] == "timeout" and failed["notice"]
    assert failed["values"] == first["values"] and failed["checked_at"] == first["checked_at"]
    assert (await client.post(editor + "/refresh", json={}, headers=headers)).status_code == 409
    assert (await client.get(editor)).json() == before
    async with sec_db.begin() as db:
        await db.execute(
            update(StoryArcExternalIdentity)
            .where(StoryArcExternalIdentity.story_arc_id == arc_id)
            .values(revision=StoryArcExternalIdentity.revision + 1)
        )
    assert not (await client.get(url)).json()["sources"][0]["values"]
    assert calls == ["4", "4"]


async def test_arc_editor_omits_unsupported_catalogs_and_conflicting_provider_details(
    authenticated_client, arc_command_setup, sec_db
):
    from pullbox.core.metadata_identity_state import IdentityVerificationState

    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = added.json()["id"]
    async with sec_db.begin() as session:
        session.add(
            StoryArcExternalIdentity(
                story_arc_id=arc_id,
                source="comicvine",
                namespace="story_arc",
                external_id="7002",
                verification_state=IdentityVerificationState.VERIFIED,
            )
        )
    fixture["calls"].clear()
    url = f"/story-arcs/{arc_id}/metadata-editor/sources"
    rows = (await client.get(url)).json()["sources"]
    assert {row["source"] for row in rows} == {"comicvine_api", "metron_api"}
    assert not fixture["calls"]
    fixture["arc_links"] = {"cv_id": 7003, "name": "Different arc"}
    await expire_arc_details(sec_db)
    rows = (await client.post(url, json={}, headers=headers)).json()["sources"]
    metron = next(row for row in rows if row["source"] == "metron_api")
    assert metron["status"] == "incompatible_response" and not metron["values"]
    assert [call.url.path for call in fixture["calls"]] == ["/api/arc/4/"]


async def test_arc_editor_rechecks_managed_title_and_leaves_untouched_fields_refreshable(
    authenticated_client, arc_command_setup, sec_db
):
    from pullbox.models.story_arc import (
        StoryArcPlacement,
        StoryArcPlacementMode,
        StoryArcPlacementOwnership,
    )

    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = added.json()["id"]
    url = f"/story-arcs/{arc_id}/metadata-editor"
    before = (await client.get(url)).json()
    assert not before["title_locked"]
    revision = {"expected_revision": before["revision"]}
    async with sec_db.begin() as db:
        member_id = await db.scalar(
            select(IssueStoryArc.id).where(IssueStoryArc.story_arc_id == arc_id).limit(1)
        )
        db.add(
            StoryArcPlacement(
                issue_story_arc_id=member_id,
                mode=StoryArcPlacementMode.COPY,
                ownership=StoryArcPlacementOwnership.MANAGED,
                placement_path="/synthetic/unchanged.cbz",
            )
        )
    blocked = await client.patch(
        url, json={**revision, "title": "Unsafe rename", "publisher": "Not saved"}, headers=headers
    )
    assert blocked.status_code == 409
    state = (await client.get(url)).json()
    assert state == {**before, "title_locked": True}
    edited = await client.patch(
        url,
        json={**revision, "publisher": "My imprint", "protection": {"publisher": True}},
        headers=headers,
    )
    assert edited.status_code == 200 and edited.json()["protected_fields"] == ["publisher"]
    fixture["arc_links"] = {"desc": "New from provider"}
    review = (
        await client.post(f"{BASE}/{arc_id}/preview", json=fixture["selection"], headers=headers)
    ).json()
    refreshed = await client.post(
        f"{BASE}/{arc_id}",
        headers=headers,
        json={
            **fixture["selection"],
            "fingerprint": review["fingerprint"],
            "expected_revision": review["changes"]["revision"],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    latest = (await client.get(url)).json()
    assert "New from provider" in latest["description"] and latest["publisher"] == "My imprint"


@pytest.mark.parametrize("operation", ["preview", "add"])
async def test_policy_change_during_real_http_has_no_open_transaction_or_writes(
    authenticated_client, arc_command_setup, sec_db, monkeypatch, operation
):
    from pullbox.services import metadata_arc_commands as commands

    fixture = arc_command_setup
    body = (
        fixture["selection"]
        if operation == "preview"
        else decision(fixture, await preview(authenticated_client, fixture))
    )
    held = []
    original = commands.load_source_runtime

    async def load(session, **kwargs):
        held.append(session)
        return await original(session, **kwargs)

    async def change_policy():
        assert held and not held[-1].in_transaction()
        async with sec_db.begin() as session:
            await session.execute(update(MetadataSourceConfig).values(revision=2))

    monkeypatch.setattr(commands, "load_source_runtime", load)
    fixture["on_request"] = change_policy
    result = await authenticated_client.post(
        BASE + ("/preview" if operation == "preview" else ""),
        json=body,
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409 and result.json()["detail"]["code"] == "source_changed"
    assert not fixture["searches"]
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(StoryArc)) == 0


async def test_response_failure_rolls_back_before_scheduling(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from fastapi import HTTPException

    from pullbox.api.v1 import metadata_arc_catalog as routes

    fixture = arc_command_setup
    body = decision(fixture, await preview(authenticated_client, fixture))

    async def fail_response(session, arc_id):
        assert await session.get(StoryArc, arc_id) is not None
        raise HTTPException(500, "Synthetic serialization failure")

    monkeypatch.setattr(routes, "_load_arc_response", fail_response)
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 500 and not fixture["searches"]
    async with sec_db() as session:
        for model in (StoryArc, Issue, Series, IssueIdentityEvent):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("source", ["gcd_api_v2", "comicvine_local", "gcd_local"])
async def test_nonexecutable_arc_sources_never_call_a_provider(
    authenticated_client, arc_command_setup, source
):
    result = await authenticated_client.post(
        BASE + "/preview",
        json={"source": source, "external_id": "4", "source_revision": 1},
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409 and not arc_command_setup["calls"]


async def test_refresh_commands_require_auth_and_csrf(authenticated_client, unauthenticated_client):
    selection = {"source": "metron_api", "external_id": "4", "source_revision": 1}
    for path, payload in (
        (f"{BASE}/1/preview", selection),
        (f"{BASE}/1", {**selection, "expected_revision": 1, "fingerprint": "a" * 64}),
    ):
        assert (await unauthenticated_client.post(path, json=payload)).status_code in {401, 403}
        assert (await authenticated_client.post(path, json=payload)).status_code == 403


async def test_real_paginated_arc_is_complete_before_adoption(
    authenticated_client, arc_command_setup
):
    fixture = arc_command_setup
    fixture["issues"] = [issue_row(1000 + i, str(i + 1)) for i in range(103)]
    snapshot = await preview(authenticated_client, fixture)
    assert len(snapshot["issues"]) == 103
    body = decision(fixture, snapshot)
    body["ordered_issue_ids"] = [row["external_id"] for row in reversed(snapshot["issues"])]
    body["skipped_issue_ids"] = []
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 201 and result.json()["membership_count"] == 103
    assert [
        r.url.params["page"] for r in fixture["calls"] if r.url.path.endswith("issue_list/")
    ] == ["1", "2", "1", "2"]
    assert all(client.client.is_closed for client in fixture["clients"])


async def test_initial_file_work_starts_after_commit_and_excludes_skipped_members(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from datetime import UTC, datetime

    from pullbox.core.issue_numbers import parse_issue_number_text
    from pullbox.models.library import FileFormat, LibraryFile
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity

    fixture = arc_command_setup
    destination = fixture["root"] / "arcs"
    destination.mkdir()
    async with sec_db.begin() as session:
        parent = Series(title="Owned parent", sort_title="Owned parent", comicvine_id=9008)
        session.add(parent)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=parent.id,
                identity_namespace="metron",
                external_id="8",
                verification_state="verified",
                evidence_kind="provider_result",
            )
        )
        for number, identifier in (("13a", "100"), ("50-x", "101")):
            issue = Issue(
                series_id=parent.id,
                issue_number_text=number,
                issue_number=parse_issue_number_text(number)[0],
                status="owned",
            )
            session.add(issue)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    identity_namespace="metron",
                    external_id=identifier,
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            path = fixture["root"] / f"{identifier}.cbz"
            path.write_bytes(b"original stays untouched")
            session.add(
                LibraryFile(
                    issue_id=issue.id,
                    library_root_id=fixture["root_id"],
                    file_path=str(path),
                    file_name=path.name,
                    file_size=path.stat().st_size,
                    file_modified_at=datetime.now(UTC),
                    file_format=FileFormat.CBZ,
                )
            )
        for key, value in {
            "enabled": "true",
            "library_root_id": str(fixture["root_id"]),
            "destination": str(destination),
            "synchronize": "false",
        }.items():
            session.add(SystemConfig(key="story_arc_files_" + key, value=value))
    executed = []

    async def run(arc_id, *, session_factory):
        assert session_factory is sec_db
        async with session_factory() as session:
            arc = await session.get(StoryArc, arc_id)
            assert arc is not None and arc.sync_enabled is False
            marker = arc.diagnostics["catalog_initial_placements"]
            assert marker["pending"] == marker["total"] == 1
            membership = await session.get(IssueStoryArc, marker["items"][0]["membership_id"])
            assert membership.source_issue_id == "101"
        executed.append(arc_id)

    monkeypatch.setattr(
        "pullbox.services.story_arc_catalog_placement.run_catalog_initial_placements", run
    )
    body = decision(fixture, await preview(authenticated_client, fixture))
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 201, result.text
    assert executed == [result.json()["id"]] and not list(destination.iterdir())
    assert (fixture["root"] / "100.cbz").read_bytes() == b"original stays untouched"


async def test_registry_command_keeps_comicvine_compatibility_columns(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from tests.unit.test_story_arc_catalog import _issue, _provider, _series

    saved = await authenticated_client.put(
        "/api/v1/metadata/sources/comicvine_api",
        json=policy(credential="synthetic-cv-arc-command-token"),
        headers=csrf(authenticated_client),
    )
    assert saved.status_code == 200, saved.text
    provider = _provider([replace(_issue(number="50"), issue_number_text="50-x")])
    provider.get_series.side_effect = lambda identifier, **kwargs: _series(identifier)
    provider.close = AsyncMock()
    monkeypatch.setattr(sources, "ComicVineProvider", lambda *args, **kwargs: provider)
    fixture = arc_command_setup
    fixture["selection"] = {
        "source": "comicvine_api",
        "external_id": "31",
        "source_revision": saved.json()["revision"],
    }
    body = decision(fixture, await preview(authenticated_client, fixture))
    body["ordered_issue_ids"], body["skipped_issue_ids"] = ["11"], []
    result = await authenticated_client.post(BASE, json=body, headers=csrf(authenticated_client))
    assert result.status_code == 201, result.text
    assert result.json()["comicvine_id"] == 31
    async with sec_db() as session:
        assert (await session.scalar(select(Series))).comicvine_id == 21
        issue = await session.scalar(select(Issue))
        assert issue.comicvine_id == 11 and issue.issue_number_text == "50-X"
    assert provider.close.await_count == 6 and not fixture["calls"]


async def test_arc_publication_refresh_only_from_fresh_verified_details(
    authenticated_client, arc_command_setup, sec_db, monkeypatch
):
    from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.providers.metadata.gcd_api_normalization import story_arc
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_baselines import load_metadata_baseline
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from pullbox.services.metadata_sources import SourceRuntime, default_policy

    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    arc_id = added.json()["id"]
    url = f"/story-arcs/{arc_id}/metadata-editor"
    before = (await client.get(url)).json()
    async with sec_db.begin() as db:
        db.add(
            StoryArcExternalIdentity(
                story_arc_id=arc_id,
                source="gcd",
                namespace="story_arc",
                external_id="904",
                verification_state=IdentityVerificationState.VERIFIED,
            )
        )
        db.add(MetadataSourceConfig(source="gcd_api_v2", enabled=True, priority=4, revision=1))
    patch = {
        "expected_revision": before["revision"],
        "protection": {"description": True, "title": True},
    }
    locked = await client.patch(url, json=patch, headers=headers)
    assert locked.status_code == 200
    hidden = {
        "sort_title",
        "language",
        "year_first_published",
        "year_first_published_uncertain",
        "disambiguation",
        "arc_notes",
    }
    assert hidden.isdisjoint(locked.json())
    assert (
        await client.patch(
            url,
            json={"expected_revision": locked.json()["revision"], "arc_notes": "no"},
            headers=headers,
        )
    ).status_code == 422
    calls = []
    source = MetadataSource.GCD_API_V2
    profile = story_arc({"id": 904, "name": "Remote title", "notes": "Original publisher note"})

    async def runtime(*args, **kwargs):
        policy = default_policy(source).model_copy(
            update={"enabled": True, "credential_configured": True, "revision": 1}
        )
        return [SourceRuntime(policy)]

    async def details(self, provider, external_id):
        calls.append((provider, external_id))
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    monkeypatch.setattr("pullbox.services.story_arc_editor_sources.load_source_runtime", runtime)
    monkeypatch.setattr(MetadataSourceRegistry, "source_availability", lambda *a: None)
    monkeypatch.setattr(MetadataSourceRegistry, "story_arc", details)
    values = (await client.post(url + "/sources", json={}, headers=headers)).json()["sources"][0][
        "values"
    ]
    assert hidden.isdisjoint(values)
    async with sec_db() as db:
        assert (await db.get(StoryArc, arc_id)).arc_notes is None
    result = await client.post(url + "/refresh", json={}, headers=headers)
    assert result.status_code == 200, result.text
    assert (
        result.json()["title"] == before["title"]
        and result.json()["description"] == before["description"]
    )
    assert result.json()["revision"] == locked.json()["revision"] + 1
    async with sec_db() as db:
        saved = await load_metadata_baseline(db, MetadataEntityKind.STORY_ARC, arc_id)
        assert (
            (await db.get(StoryArc, arc_id)).arc_notes
            == saved.snapshot.values.arc_notes
            == "Original publisher note"
        )
        assert next(o for o in saved.snapshot.origins if o.field == "arc_notes").source is source
    assert (await client.post(url + "/refresh", json={}, headers=headers)).json() == result.json()
    profile.external_id = "905"
    assert (await client.post(url + "/refresh", json={}, headers=headers)).status_code == 409
    assert calls == [(source, "904")] * 4


async def test_arc_refresh_preserves_locks_and_reads_only_details(
    authenticated_client, arc_command_setup
):
    client, fixture = authenticated_client, arc_command_setup
    headers = csrf(client)
    added = await client.post(
        BASE, json=decision(fixture, await preview(client, fixture)), headers=headers
    )
    url = f"/story-arcs/{added.json()['id']}/metadata-editor"
    before = (await client.get(url)).json()
    locked = await client.patch(
        url,
        json={"expected_revision": before["revision"], "protection": {"description": True}},
        headers=headers,
    )
    assert locked.status_code == 200
    fixture["calls"].clear()
    fixture["arc_links"] = {"name": "New title", "desc": "Not adopted"}
    assert (await client.post(url + "/refresh", json={})).status_code == 403
    resp = await client.post(url + "/refresh", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "New title" and not resp.json()["description"]
    assert resp.json()["protected_fields"] == ["description"]
    assert resp.json()["source_labels"]["title"] == "Metron"
    assert [call.url.path for call in fixture["calls"]] == ["/api/arc/4/"]

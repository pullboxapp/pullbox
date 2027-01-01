"""Exercise approved additions using actual catalog writers and offline providers."""

import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.config import SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.story_arc import IssueStoryArc
from pullbox.services.auth_service import AuthService
from tests.api.test_gcd_api_series_add import gcd_add_setup as gcd_add_setup
from tests.api.test_gcd_local import watchmen_catalog as watchmen_catalog
from tests.api.test_source_arc_catalog_api import arc_command_setup as arc_command_setup
from tests.api.test_source_series_add_api import source_add_setup as source_add_setup
from tests.ui.test_locg_add_series import managed as managed
from tests.ui.test_locg_add_series import reader as reader

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]

SERIES = "/series"
ARCS = "/story-arcs"


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def call(sec_db, sec_user, unauthenticated_client, tmp_path):
    grants = (ApiScope.READ, ApiScope.METADATA, ApiScope.LIBRARY, ApiScope.ACQUISITION)
    keys = {}
    async with sec_db.begin() as db:
        for name, count in (("read", 1), ("editor", 2), ("writer", 3), ("other", 3), ("search", 4)):
            raw, _ = await AuthService.generate_api_key(
                db, sec_user.id, name, scopes=grants[:count]
            )
            keys[name] = {"X-API-Key": raw}

    async def request(path, body=None, *, key="writer", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST", "/api/v2/add" + path, headers=keys[key], json=body
        )
        assert response.status_code == status, (path, response.text[:200])
        for secret in (str(tmp_path), "synthetic-", "fingerprint", "/api/v1/"):
            assert secret not in response.text
        return response.json()

    return request


def series_choice(setup, **options):
    return {k: v for k, v in setup["body"].items() if k != "source_revision"} | options


def approve(review, **options):
    return {"confirmation": review["confirmation"], "confirm_add": True, **options}


async def test_series_logical_by_default_and_key_bound(call, source_add_setup, sec_db):
    setup = source_add_setup
    choice = series_choice(setup)
    options = await call("/options")
    assert choice["library_root_id"] in [r["id"] for r in options["roots"]]
    await call(SERIES + "/preview", choice, key="read", status=403)
    await call(SERIES + "/preview", {**choice, "title": "forged"}, status=422)
    assert not setup["calls"]
    review = await call(SERIES + "/preview", choice)
    assert review["title"] == "Fixture 8" and len(review["issues"]) == 3
    assert not review["search"] and not review["requires_file_write"]
    async with sec_db() as db:
        assert await db.scalar(select(Series)) is None
    await call(SERIES + "/confirm", approve(review), key="editor", status=403)
    await call(SERIES + "/confirm", approve(review), key="other", status=409)
    await call(ARCS + "/confirm", approve(review), status=409)
    await call(SERIES + "/confirm", approve(review, confirm_add=1), status=422)
    await call(SERIES + "/confirm", approve(review, confirm_add=False), status=422)
    await call(SERIES + "/confirm", approve(review, confirm_write=True), status=409)
    added = await call(SERIES + "/confirm", approve(review), status=201)
    calls = len(setup["calls"])
    await call(SERIES + "/confirm", approve(review), status=409)
    assert len(setup["calls"]) == calls
    async with sec_db() as db:
        series = (await db.scalars(select(Series))).one()
        assert series.id == added["id"] and not series.monitored
        assert series.preferred_library_root_id == choice["library_root_id"]
        assert list(await db.scalars(select(Issue.status))) == [IssueStatus.SKIPPED] * 3
    assert not list(setup["root"].iterdir())


@pytest.mark.parametrize("change", ["root", "catalog", "access"])
async def test_stale_series_review_aborts_before_publication(
    call, source_add_setup, sec_db, change, tmp_path
):
    setup = source_add_setup
    choice = series_choice(setup, create_folder=True)
    review = await call(SERIES + "/preview", choice)
    if change == "catalog":
        setup["profile"]["name"] = "Replacement"
    else:
        async with sec_db.begin() as db:
            root = await db.get(LibraryRoot, choice["library_root_id"])
            if change == "access":
                root.allow_managed_writes = False
            else:
                new = tmp_path / "different"
                new.mkdir()
                root.path = str(new)
    await call(SERIES + "/confirm", approve(review, confirm_write=True), status=409)
    async with sec_db() as db:
        assert await db.scalar(select(Series)) is None
    assert not list(setup["root"].iterdir())


async def test_explicit_series_folder_sidecar_and_search(
    call, source_add_setup, sec_db, monkeypatch
):
    from pullbox.api.v2 import additions
    from pullbox.core.events import EventBus, SeriesAdded

    events = []
    bus = EventBus()

    async def record(event):
        events.append(event.series_id)

    bus.subscribe(SeriesAdded, record)
    monkeypatch.setattr(additions, "get_event_bus", lambda: bus)
    choice = series_choice(
        source_add_setup, search=True, create_folder=True, create_series_json=True
    )
    review = await call(SERIES + "/preview", choice, key="search")
    assert review["search"] and review["requires_file_write"]
    body = approve(review, confirm_write=True, confirm_search=True)
    await call(SERIES + "/confirm-and-search", body, status=403)
    await call(SERIES + "/confirm", approve(review, confirm_write=True), key="search", status=409)
    await call(
        SERIES + "/confirm-and-search",
        approve(review, confirm_search=True),
        key="search",
        status=409,
    )
    assert not events
    result = await call(SERIES + "/confirm-and-search", body, key="search", status=201)
    assert events == [result["id"]]
    async with sec_db() as db:
        series = await db.get(Series, result["id"])
        assert series.monitored and (Path(series.path) / "series.json").is_file()


async def test_arc_discovery_order_and_logical_policy(call, arc_command_setup, sec_db):
    setup = arc_command_setup
    result = await call(ARCS + "/search", {"query": "Native arc", "sources": ["metron_api"]})
    assert result["results"][0]["external_id"] == "4"
    async with sec_db.begin() as db:
        db.add(SystemConfig(key="story_arc_files_enabled", value="true"))
    choice = {"source": "metron_api", "external_id": "4", "library_root_id": setup["root_id"]}
    await call(ARCS + "/preview", {**choice, "ordered_issue_ids": ["100", "100"]}, status=409)
    review = await call(
        ARCS + "/preview",
        {**choice, "ordered_issue_ids": ["101", "100"], "skipped_issue_ids": ["100"]},
    )
    assert [i["external_id"] for i in review["issues"]] == ["101", "100"]
    assert not review["requires_file_write"] and review["issues"][1]["skipped"]
    result = await call(ARCS + "/confirm", approve(review), status=201)
    await call(ARCS + "/confirm", approve(review), status=409)
    async with sec_db() as db:
        arc = await db.get(StoryArc, result["id"])
        assert not arc.monitored and not arc.sync_enabled and arc.target_library_root_id is None
        assert len(list(await db.scalars(select(IssueStoryArc)))) == 2
    assert not setup["searches"] and not list(setup["root"].iterdir())


async def test_arc_search_needs_approval_and_unchanged_policy(call, arc_command_setup, sec_db):
    setup = arc_command_setup
    choice = {
        "source": "metron_api",
        "external_id": "4",
        "library_root_id": setup["root_id"],
        "search": True,
    }
    review = await call(ARCS + "/preview", choice, key="search")
    async with sec_db.begin() as db:
        (await db.get(SystemConfig, "search_on_add_default")).value = "false"
    await call(
        ARCS + "/confirm-and-search", approve(review, confirm_search=True), key="search", status=409
    )
    async with sec_db() as db:
        assert await db.scalar(select(StoryArc)) is None
    assert not setup["searches"]


async def test_locg_edition_add_keeps_parent_and_never_reloads_catalog(
    call, managed, reader, sec_db
):
    q = "Thor by Straczynski"
    discovery = await call(SERIES + "/locg/search", {"query": q})
    book = next(row for row in discovery["results"] if row["external_id"] == "9827427")
    assert book["edition_parent_id"] == "108391"
    async with sec_db.begin() as db:
        db.add(SystemConfig(key="search_on_add_default", value="true"))
    root = (await call("/options"))["roots"][0]
    choice = {
        "source": "locg",
        "query": q,
        "external_id": "9827427",
        "edition_parent_id": "108391",
        "library_root_id": root["id"],
    }
    review = await call(SERIES + "/preview", choice)
    assert len(review["issues"]) == 1
    added = await call(SERIES + "/confirm", approve(review), status=201)
    async with sec_db() as db:
        series = await db.get(Series, added["id"])
        assert not series.monitored and series.path is None
        assert (await db.scalar(select(Issue))).status == IssueStatus.SKIPPED
    reader.catalog.assert_not_called()
    reader.issue_details.assert_not_called()


async def test_locg_pending_page_only_approves_complete_catalog(call, managed, reader):
    from pullbox.providers.metadata.locg import CatalogPage, Publication

    q = "Thor by Straczynski"
    await call(SERIES + "/locg/search", {"query": q})
    reader.spacing_remaining = 8
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=108391,
            offset=0,
            lazy=True,
            more=True,
            items=(Publication(id=601, title="Thor #1"),),
        ),
        CatalogPage(
            series_id=108391, offset=1, lazy=True, items=(Publication(id=602, title="Thor #2"),)
        ),
    ]
    root = (await call("/options"))["roots"][0]
    choice = {"source": "locg", "query": q, "external_id": "108391", "library_root_id": root["id"]}
    pending = await call(SERIES + "/preview", choice, status=202)
    assert pending["next_page"] == 2 and "confirmation" not in pending
    review = await call(SERIES + "/preview", choice)
    assert [i["external_id"] for i in review["issues"]] == ["601", "602"]
    await call(SERIES + "/confirm", approve(review), status=201)
    assert reader.catalog.await_count == 2
    reader.issue_details.assert_not_called()


async def test_series_discovery_preserves_source_outcomes(call, monkeypatch, tmp_path):
    from pullbox.providers.metadata import sources
    from tests.unit.test_catalog_reader import installed_reader

    local = installed_reader(tmp_path)
    monkeypatch.setattr(sources, "get_catalog_reader", lambda: local)
    result = await call(
        SERIES + "/search",
        {"query": "Dark Knight", "sources": ["comicvine_local", "metron_api"]},
        key="editor",
    )
    assert result["results"][0]["external_id"] == "10"
    assert [o["status"] for o in result["sources"]] == ["ok", "disabled"]


async def test_gcd_api_uses_canonical_catalog(call, gcd_add_setup, sec_db):
    choice = series_choice(gcd_add_setup)
    review = await call(SERIES + "/preview", choice)
    assert review["title"] == "Badrock" and len(review["issues"]) == 2
    result = await call(SERIES + "/confirm", approve(review), status=201)
    async with sec_db() as db:
        assert (await db.get(Series, result["id"])).issue_count == 2


async def test_gcd_local_requires_approval_for_exact_exclusions(call, watchmen_catalog, sec_db):
    _, root, body = watchmen_catalog
    review = await call(SERIES + "/preview", series_choice({"body": body}))
    assert [i["number"] for i in review["issues"] if i["excluded"]] == ["1 [2nd Printing]"]
    await call(SERIES + "/confirm", approve(review), status=409)
    result = await call(SERIES + "/confirm", approve(review, confirm_exclusions=True), status=201)
    async with sec_db() as db:
        assert (await db.get(Series, result["id"])).issue_count == 12
    assert not list(root.iterdir())


async def test_expired_preview_and_changed_catalog_revision_stop_before_fetch(
    call, source_add_setup, sec_db, monkeypatch
):
    from itsdangerous import TimestampSigner

    from pullbox.models.metadata_source import MetadataSourceConfig

    review = await call(SERIES + "/preview", series_choice(source_add_setup))
    calls = len(source_add_setup["calls"])
    with monkeypatch.context() as expired:
        now = TimestampSigner(b"test").get_timestamp()
        expired.setattr(TimestampSigner, "get_timestamp", lambda _: now + 901)
        await call(SERIES + "/confirm", approve(review), status=409)
    async with sec_db.begin() as db:
        policy = await db.scalar(
            select(MetadataSourceConfig).where(MetadataSourceConfig.source == "metron_api")
        )
        policy.revision += 1
    await call(SERIES + "/confirm", approve(review), status=409)
    assert len(source_add_setup["calls"]) == calls


async def test_arc_placement_and_search_are_separately_approved(
    call, arc_command_setup, sec_db, monkeypatch, sec_app
):
    from datetime import UTC, datetime

    from pullbox.models.library import FileFormat, LibraryFile
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity

    setup = arc_command_setup
    target = setup["root"] / "arcs"
    target.mkdir()
    comic = setup["root"] / "100.cbz"
    comic.write_bytes(b"preserve me")
    async with sec_db.begin() as db:
        parent = Series(title="Owned parent", sort_title="Owned parent", comicvine_id=9008)
        db.add(parent)
        await db.flush()
        issue = Issue(series_id=parent.id, issue_number_text="13a", issue_number=13, status="owned")
        db.add(issue)
        await db.flush()
        proof = dict(
            identity_namespace="metron",
            verification_state="verified",
            evidence_kind="provider_result",
        )
        db.add(SeriesExternalIdentity(series_id=parent.id, external_id="8", **proof))
        db.add(IssueExternalIdentity(issue_id=issue.id, external_id="100", **proof))
        db.add(
            LibraryFile(
                issue_id=issue.id,
                library_root_id=setup["root_id"],
                file_path=str(comic),
                file_name=comic.name,
                file_size=comic.stat().st_size,
                file_modified_at=datetime.now(UTC),
                file_format=FileFormat.CBZ,
            )
        )
        for name, value in {
            "enabled": "true",
            "library_root_id": str(setup["root_id"]),
            "destination": str(target),
            "synchronize": "false",
        }.items():
            db.add(SystemConfig(key="story_arc_files_" + name, value=value))
    executed = []

    async def placed(arc_id, *, session_factory):
        assert session_factory is sec_db
        async with sec_db() as db:
            assert await db.get(StoryArc, arc_id)
        executed.append(arc_id)

    monkeypatch.setattr(sec_app.state, "db_session_factory", sec_db, raising=False)
    monkeypatch.setattr(
        "pullbox.services.story_arc_catalog_placement.run_catalog_initial_placements", placed
    )
    choice = {
        "source": "metron_api",
        "external_id": "4",
        "library_root_id": setup["root_id"],
        "search": True,
        "place_files": True,
    }
    review = await call(ARCS + "/preview", choice, key="search")
    assert review["requires_file_write"]
    assert review["placement_destination"]["id"] == setup["root_id"]
    assert {i["series_title"] for i in review["issues"]} == {"Parent eight"}
    await call(
        ARCS + "/confirm-and-search", approve(review, confirm_search=True), key="search", status=409
    )
    assert not setup["searches"] and not executed
    result = await call(
        ARCS + "/confirm-and-search",
        approve(review, confirm_write=True, confirm_search=True),
        key="search",
        status=201,
    )
    assert setup["searches"] == executed == [result["id"]]
    assert comic.read_bytes() == b"preserve me"

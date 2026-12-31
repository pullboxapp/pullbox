"""Experimental Add Series discovery against disposable provider responses only."""

import io
import re
import sys
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from sqlalchemy import func, select, update

from pullbox.core.metadata_identity import (
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.providers.metadata.locg import CatalogPage, Publication
from pullbox.services.metadata_baselines import load_metadata_baseline
from tests.api.test_metadata_sources_api import csrf

sys.path.insert(0, str(Path(__file__).parents[1]))
pytest_plugins = ["conftest_security"]

QUERY = "/series/add?source=locg&q=Thor+by+Straczynski"
CATALOG = "/htmx/series/locg-issues?q=Thor+by+Straczynski&series_id=108391"
ADD = "/htmx/series/locg-add"


@pytest.fixture
async def managed(sec_db, tmp_path):
    async with sec_db.begin() as session:
        session.add(
            LibraryRoot(
                name="Test",
                path=str(tmp_path),
                allow_managed_writes=True,
                enabled=True,
                is_default_managed_destination=True,
            )
        )
    return tmp_path


@pytest.mark.parametrize(
    "suffix,kind",
    [
        ("GN TP", "graphic_novel"),
        ("TP", "tpb"),
        ("HC", "hardcover"),
        ("Omnibus HC", "omnibus"),
        ("Compendium TP", "compendium"),
    ],
)
async def test_add_collected_volumes_under_one_parent(
    authenticated_client, reader, sec_db, managed, suffix, kind
):
    from pullbox.providers.metadata.locg import EditionDetail, LocgDiscovery
    from pullbox.services import locg_refresh
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    client = authenticated_client
    await client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        lazy=True,
        items=(
            Publication(
                id=62, title=f"Thor Vol. 2 {suffix}", slug="thor-vol-2", store_date=date(2008, 1, 2)
            ),
            Publication(
                id=61,
                title=f"Thor Volume 1 {suffix}",
                slug="thor-vol-1",
                store_date=date(2007, 1, 2),
            ),
            Publication(id=63, title=f"Thor Volume 1 {suffix}", variant_of=61),
        ),
    )
    preview = (await client.get(CATALOG)).json()
    assert preview["issue_count"] == 2 and preview["edition_count"] == 0, preview
    body = {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}
    response = await client.post(ADD, json=body, headers=csrf(client))
    assert response.status_code == 201, response.text
    async with sec_db() as db:
        series = await db.scalar(select(Series))
        assert (series.series_type.value, series.issue_count) == (kind, 2)
        assert (await db.scalar(select(SeriesExternalIdentity))).external_id == "108391"
        issues = (await db.scalars(select(Issue).order_by(Issue.issue_number))).all()
        assert [i.issue_number_text for i in issues] == ["1", "2"]
        state = await read_series_refresh_state(db, series.id, issue_ids=(issues[1].id,))
        baseline = state.series.baseline
        assert baseline and baseline.values.issue_count == 2
        assert baseline.values.series_type == kind
        assert baseline.values.title == series.title
        assert not baseline.values.description
        editor = await locg_refresh.prepare_issue(db, LocgDiscovery(reader), state)
        assert editor and isinstance(editor.linked, EditionDetail)
        assert editor.linked.id == 62 and editor.linked.title == f"Thor Vol. 2 {suffix}"
    reader.issue_details.assert_not_awaited()


async def test_add_verified_profile_once_after_confirmation(
    authenticated_client, reader, sec_db, managed
):
    from pullbox.providers.metadata.locg import SeriesOverview
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    page = reader.series.return_value
    hit = page.items[0].model_copy(update={"slug": "thor"})
    reader.series.return_value = page.model_copy(update={"items": (hit,)})
    reader.series_details.return_value = hit.model_copy(
        update={
            "overview": SeriesOverview(
                description="New adventures.",
                language="en",
                year_end=2009,
                genres="Fantasy",
                keywords="Magic\nModern Age",
            )
        }
    )
    client = authenticated_client
    await client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=2,
        items=(Publication(id=601, title="Thor #1"), Publication(id=602, title="Thor #2")),
    )
    preview = (await client.get(CATALOG)).json()
    body = {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}
    assert (
        await client.post(ADD, json={**body, "token": "0" * 64}, headers=csrf(client))
    ).status_code == 409
    reader.series_details.assert_not_awaited()
    response = await client.post(ADD, json=body, headers=csrf(client))
    assert response.status_code == 201, response.text
    reader.series_details.assert_awaited_once_with(108391, "thor")
    reader.issue_details.assert_not_awaited()
    async with sec_db() as db:
        state = await read_series_refresh_state(db, response.json()["id"])
        values = state.series.values
        baseline = state.series.baseline
        assert baseline and state.series.baseline_revision == 1
        expected = {
            "sort_title": "normalization",
            "series_type": "classification",
            "status": "lifecycle",
            "issue_count": "catalog",
        }
        assert {o.field: o.derivation for o in baseline.origins if o.field in expected} == expected
        for key in expected:
            assert getattr(baseline.values, key) == getattr(values, key) is not None
        assert (values.year_end, values.language, values.description) == (
            2009,
            "en",
            "New adventures.",
        )
        assert values.genres == ("Fantasy",)
        assert values.keywords == ("Magic", "Modern Age")
        assert not any(issue.values.keywords for issue in state.issues)


async def test_locg_add_only_reviewed_primary_issues(authenticated_client, reader, sec_db, managed):
    client = authenticated_client
    await client.get(QUERY)
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=108391,
            offset=0,
            lazy=True,
            more=True,
            items=(
                Publication(
                    id=602,
                    title="Thor variant #1",
                    variant_of=601,
                    slug="thor-variant",
                    store_date=date(2007, 7, 11),
                ),
                Publication(id=603, title="Thor #-1", year=2006),
                Publication(id=604, title="Thor Annual #1"),
            ),
        ),
        CatalogPage(
            series_id=108391,
            offset=3,
            lazy=True,
            items=(
                Publication(id=601, title="Thor #1", slug="thor-1", store_date=date(2007, 7, 5)),
                Publication(id=605, title="Thor Vol. 1 TP"),
                Publication(id=606, title="Thor #1000", store_date=date(2030, 1, 2)),
            ),
        ),
    ]
    assert not (await client.get(CATALOG)).json().get("add")
    preview = (await client.get(CATALOG + "&page=2")).json()
    assert not preview["complete"] and "separate series total" in preview["notice"]
    body = {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}
    headers = csrf(client)
    assert (
        await client.post(ADD, json={**body, "title": "Injected"}, headers=headers)
    ).status_code == 422
    assert (
        await client.post(ADD, json={**body, "token": "0" * 64}, headers=headers)
    ).status_code == 409
    result = await client.post(ADD, json=body, headers=headers)
    assert result.status_code == 201, result.text
    assert (await client.post(ADD, json=body, headers=headers)).status_code == 409
    assert (await client.get(f"/series/{result.json()['id']}")).status_code == 200
    editor = await client.get(f"/api/v1/series/{result.json()['id']}/metadata-editor/sources")
    row = next(r for r in editor.json()["sources"] if r["source"] == "locg")
    assert row["values"] == {"title": "Thor", "year_start": "2007", "publisher": "Marvel Comics"}
    reader.series.assert_awaited_once()
    async with sec_db() as session:
        series = (await session.scalars(select(Series))).one()
        assert (series.title, series.issue_count, series.year_start) == ("Thor", 3, 2007)
        assert "X-Pullbox-Series-Json" not in result.headers
        assert not (Path(series.path) / "series.json").exists()
        assert series.comicvine_id is None and series.metadata_source == "locg"
        parent = (await session.scalars(select(SeriesExternalIdentity))).one()
        assert (
            parent.external_id == "108391" and parent.identity_namespace == IdentityNamespace.LOCG
        )
        rows = (
            await session.execute(
                select(Issue.issue_number_text, IssueExternalIdentity.external_id)
                .join(IssueExternalIdentity, Issue.id == IssueExternalIdentity.issue_id)
                .where(
                    IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                    IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                )
            )
        ).all()
        assert dict(rows) == {"-1": "603", "1": "601", "1000": "606"}
        issues = {i.issue_number_text: i for i in await session.scalars(select(Issue))}
        assert issues["-1"].store_date is None
        assert issues["1"].store_date == date(2007, 7, 5)
        assert issues["1000"].store_date == date(2030, 1, 2)
        assert all(i.release_date is None for i in issues.values())
        baseline = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, issues["1"].id)
        assert baseline and baseline.snapshot.values.store_date == date(2007, 7, 5)
        origin = next(o for o in baseline.snapshot.origins if o.field == "store_date")
        assert origin.provider_managed and origin.copied_from == "locg"
        addresses = (
            await session.execute(
                select(IssueExternalIdentity.external_id, IssueExternalIdentity.resource_url)
            )
        ).all()
        assert dict(addresses) == {
            "603": None,
            "601": "https://leagueofcomicgeeks.com/comic/601/thor-1",
            "606": None,
        }
    assert len(list(managed.iterdir())) == 1
    assert [call[0] for call in reader.mock_calls] == [
        "series",
        "publications",
        "catalog",
        "catalog",
    ]


async def test_locg_add_dates_span_multiple_baseline_batches(
    authenticated_client, reader, sec_db, managed
):
    client = authenticated_client
    await client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=201,
        items=tuple(
            Publication(id=i, title=f"Thor #{i}", store_date=date(2007, 1, 1))
            for i in range(1, 202)
        ),
    )
    preview = (await client.get(CATALOG)).json()
    while preview["has_next"]:
        preview = (await client.get(CATALOG + f"&page={preview['page'] + 1}")).json()
    body = {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}
    assert (await client.post(ADD, json=body, headers=csrf(client))).status_code == 201
    async with sec_db() as session:
        assert await session.scalar(select(func.count(Issue.store_date))) == 201
        last = await session.scalar(select(Issue.id).where(Issue.issue_number_text == "201"))
        baseline = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, last)
        assert baseline and baseline.snapshot.values.store_date == date(2007, 1, 1)
    assert [call[0] for call in reader.mock_calls] == ["series", "publications", "catalog"]


@pytest.mark.parametrize(
    "second",
    [
        Publication(id=602, title="Thor #01"),
        Publication(id=602, title="Thor #2 and #3"),
        Publication(id=602, title="Thor variant", variant_of=999),
    ],
)
async def test_locg_ambiguous_catalog_blocks_add(authenticated_client, reader, managed, second):
    await authenticated_client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391, offset=0, total=2, items=(Publication(id=601, title="Thor #1"), second)
    )
    preview = (await authenticated_client.get(CATALOG)).json()
    assert not preview.get("add") and preview["notice"]


async def test_locg_add_expires_without_fetching(authenticated_client, reader, sec_app, managed):
    client = authenticated_client
    await client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391, offset=0, total=1, items=(Publication(id=601, title="Thor #1"),)
    )
    preview = (await client.get(CATALOG)).json()
    body = {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}
    sec_app.state.locg_discovery._clock = lambda: float("inf")
    assert (await client.post(ADD, json=body, headers=csrf(client))).status_code == 409
    reader.catalog.assert_awaited_once()
    assert not list(managed.iterdir())


@pytest.fixture
async def reviewed(authenticated_client, reader, managed):
    await authenticated_client.get(QUERY)
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=2,
        items=(Publication(id=601, title="Thor #1"), Publication(id=602, title="Thor #2")),
    )
    preview = (await authenticated_client.get(CATALOG)).json()
    return {"q": "Thor by Straczynski", "series_id": "108391", "token": preview["add"]["token"]}


@pytest.mark.parametrize("edition", [True, False])
async def test_reviewed_locg_add_can_create_initial_sidecar(
    authenticated_client, reader, managed, sec_db, edition
):
    import json

    from tests.unit.test_story_arc_catalog import _root_policy

    async with sec_db.begin() as session:
        root = (await session.scalars(select(LibraryRoot))).one()
        session.add(
            _root_policy(root.id, "{Series} [{LocgSeriesId}] [{PublicationType}] [{EditionType}]")
        )
    client = authenticated_client
    await client.get(QUERY)
    item = Publication(id=601, title="Thor Omnibus HC" if edition else "Thor #1")
    reader.catalog.return_value = CatalogPage(series_id=108391, offset=0, total=1, items=(item,))
    info = (await client.get(CATALOG + ("&publication_id=9827427" if edition else ""))).json()
    body = {
        "q": "Thor by Straczynski",
        "series_id": "108391",
        "token": info["add"]["token"],
        "create_series_json": True,
    }
    if edition:
        body["publication_id"] = "9827427"
    saved = await client.post(ADD, json=body, headers=csrf(client))
    assert saved.status_code == 201, saved.text
    assert saved.headers["X-Pullbox-Series-Json"] == "created"
    async with sec_db() as session:
        series = (await session.scalars(select(Series))).one()
        sidecar = Path(series.path) / "series.json"
        assert info["add"]["folder"] == Path(series.path).name
        assert "108391" in info["add"]["folder"] and "9827427" not in info["add"]["folder"]
        original = sidecar.read_bytes()
        snapshot = json.loads(original)["pullbox"]["snapshot"]
        assert snapshot["values"]["title"] == series.title
        assert not edition or not snapshot["identities"]
    assert (await client.post(ADD, json=body, headers=csrf(client))).status_code == 409
    assert sidecar.read_bytes() == original


async def test_edition_changed_before_sidecar_write_needs_review(
    authenticated_client, reader, managed, sec_db, monkeypatch
):
    from pullbox.services import series_sidecar

    write = series_sidecar._write_targets

    async def change_link(session, binding, targets):
        async with sec_db.begin() as worker:
            await worker.execute(update(IssueExternalIdentity).values(external_id="1324567"))
        return await write(session, binding, targets)

    monkeypatch.setattr(series_sidecar, "_write_targets", change_link)
    client = authenticated_client
    await client.get(QUERY)
    info = (await client.get(CATALOG + "&publication_id=9827427")).json()
    body = {
        "q": "Thor by Straczynski",
        "series_id": "108391",
        "publication_id": "9827427",
        "token": info["add"]["token"],
        "create_series_json": True,
    }
    saved = await client.post(ADD, json=body, headers=csrf(client))
    assert saved.status_code == 201, saved.text
    assert saved.headers["X-Pullbox-Series-Json"] == "review"
    async with sec_db() as session:
        series = (await session.scalars(select(Series))).one()
        assert not (Path(series.path) / "series.json").exists()


@pytest.fixture
def card_art(reader, managed, monkeypatch):
    covers = managed / ".covers"
    monkeypatch.setattr(
        "pullbox.services.cover_cache_service.resolve_covers_dir", AsyncMock(return_value=covers)
    )
    page = reader.series.return_value
    reader.series.return_value = page.model_copy(
        update={
            "items": (page.items[0].model_copy(update={"cover_id": 601}),),
        }
    )
    jpeg = io.BytesIO()
    Image.new("RGB", (130, 210), "green").save(jpeg, "JPEG")
    reader.cached_thumbnail = Mock(return_value=jpeg.getvalue())
    return covers, jpeg.getvalue()


async def test_locg_add_saves_only_a_local_cover(
    authenticated_client, card_art, reader, reviewed, sec_db
):
    client = authenticated_client
    covers, pixels = card_art
    assert not covers.exists()
    assert (
        await client.post(ADD, json={**reviewed, "cover_id": 456}, headers=csrf(client))
    ).status_code == 422
    assert not covers.exists()
    added = await client.post(ADD, json=reviewed, headers=csrf(client))
    assert added.status_code == 201
    series_id = added.json()["id"]
    reader.cached_thumbnail.assert_called_once_with(601)
    reader.thumbnail.assert_not_awaited()
    assert (covers / str(series_id) / "series.jpg").read_bytes() == pixels
    async with sec_db() as session:
        saved = await session.get(Series, series_id)
        assert saved.cover_url is None and saved.cover_path == f"/api/v1/series/{series_id}/cover"
        assert not await session.scalar(select(Issue.id).where(Issue.cover_path.is_not(None)))
    assert (await client.get(f"/api/v1/series/{series_id}/cover")).content == pixels


@pytest.mark.parametrize("blocked", ["occupied", "symlink", "unwritable", "expired"])
async def test_locg_optional_cover_does_not_replace_or_block_add(
    authenticated_client, card_art, reader, reviewed, sec_db, blocked, managed
):
    covers, _ = card_art
    original = managed / "existing"
    original.mkdir()
    if blocked == "occupied":
        covers.mkdir()
        original = covers / "1"
        original.mkdir()
    elif blocked == "symlink":
        covers.symlink_to(original, target_is_directory=True)
    elif blocked == "unwritable":
        covers.write_bytes(b"not a directory")
    else:
        reader.cached_thumbnail.return_value = None
    (original / "series.jpg").write_bytes(b"existing")
    client = authenticated_client
    response = await client.post(ADD, json=reviewed, headers=csrf(client))
    assert response.status_code == 201
    assert (original / "series.jpg").read_bytes() == b"existing"
    assert list(original.iterdir()) == [original / "series.jpg"]
    async with sec_db() as session:
        saved = await session.get(Series, response.json()["id"])
        assert saved.cover_path is None and saved.cover_url is None
    reader.thumbnail.assert_not_awaited()


async def test_locg_add_requires_enabled_reader_session_and_csrf(
    authenticated_client,
    unauthenticated_client,
    sec_app,
    reviewed,
    managed,
):
    client = authenticated_client
    assert (await unauthenticated_client.post(ADD, json=reviewed)).status_code in (401, 403)
    assert (await client.post(ADD, json=reviewed)).status_code == 403
    sec_app.state.locg_discovery = None
    assert (await client.post(ADD, json=reviewed, headers=csrf(client))).status_code == 422
    assert not list(managed.iterdir())


async def test_locg_changed_destination_requires_new_confirmation(
    authenticated_client,
    reviewed,
    managed,
    sec_db,
):
    client = authenticated_client
    other = managed / "other"
    other.mkdir()
    async with sec_db.begin() as session:
        root = (await session.scalars(select(LibraryRoot))).one()
        root.path = str(other)
    assert (await client.post(ADD, json=reviewed, headers=csrf(client))).status_code == 409
    assert not list(other.iterdir())
    async with sec_db() as session:
        assert not await session.scalar(select(func.count(Series.id)))


async def test_locg_issue_owner_conflict_rolls_back_entire_selection(
    authenticated_client,
    reviewed,
    managed,
    sec_db,
):
    client = authenticated_client
    async with sec_db.begin() as session:
        other = Series(title="Other", sort_title="Other")
        session.add(other)
        await session.flush()
        owned = Issue(series_id=other.id, issue_number=2, issue_number_text="2")
        session.add(owned)
        await session.flush()
        session.add(
            IssueExternalIdentity(
                issue_id=owned.id,
                identity_namespace=IdentityNamespace.LOCG,
                external_id="602",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
    assert (await client.post(ADD, json=reviewed, headers=csrf(client))).status_code == 409
    async with sec_db() as session:
        assert (await session.scalars(select(Series.title))).all() == ["Other"]
        assert (await session.scalars(select(IssueExternalIdentity.external_id))).all() == ["602"]
        assert not await session.scalar(select(func.count(SeriesExternalIdentity.id)))
        assert await session.scalar(select(func.count(Issue.id))) == 1
    assert not list(managed.iterdir())


async def test_locg_late_commit_failure_removes_only_new_folder(
    authenticated_client,
    card_art,
    reviewed,
    managed,
    sec_db,
    monkeypatch,
):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from pullbox.services import locg_series_add

    bus = AsyncMock()
    monkeypatch.setattr(locg_series_add, "get_event_bus", lambda: bus)
    client = authenticated_client
    existing = managed / "keep"
    existing.mkdir()
    observed = []

    def fail_commit(session):
        if not session.in_nested_transaction() and len(list(managed.iterdir())) > 1:
            observed.append(True)
            raise OSError("Simulated late write failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        assert (await client.post(ADD, json=reviewed, headers=csrf(client))).status_code == 409
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert observed and list(managed.iterdir()) == [existing]
    assert not card_art[0].exists()
    bus.emit.assert_not_awaited()
    async with sec_db() as session:
        assert not await session.scalar(select(func.count(Series.id)))
        assert not await session.scalar(select(func.count(Issue.id)))


@pytest.fixture
def reader(sec_app, monkeypatch):
    from pullbox.core import metadata_proxy
    from pullbox.providers.metadata.locg import (
        LocgDiscovery,
        Publication,
        PublicationPage,
        SeriesHit,
        SeriesPage,
    )

    source = AsyncMock()
    source.series.return_value = SeriesPage(
        items=(SeriesHit(id=108391, title="Thor", year=2007, publisher="Marvel Comics"),),
        total=1,
    )
    source.publications.return_value = PublicationPage(
        series_id=108391,
        items=(
            Publication(
                id=8353193, title="Thor by Straczynski & Gillen Omnibus HC", variant_of=9827427
            ),
            Publication(id=9827427, title="Thor by Straczynski & Gillen Omnibus HC", year=2024),
            Publication(id=5298382, title="Thor by J. Michael Straczynski Vol. 3 TP"),
            Publication(id=108391, title="An unrelated book HC"),
            Publication(id=777, title="Thor #1"),
        ),
        total=5,
    )
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    sec_app.state.locg_discovery = LocgDiscovery(source)
    return source


async def test_locg_search_pages_advance_only_on_demand(authenticated_client, reader):
    from pullbox.providers.metadata.locg import SeriesHit, SeriesPage

    reader.series.side_effect = [
        SeriesPage(items=(SeriesHit(id=101, title="Alpha"),), total=1, more=True),
        SeriesPage(items=(SeriesHit(id=102, title="Thor"),), total=1),
    ]
    first = await authenticated_client.get(QUERY)
    assert "Load more LOCG results" in first.text
    cursor = re.search(r'"X-Pullbox-LOCG-More":\s*"([0-9a-f]{32})"', first.text)[1]
    quick = await authenticated_client.get(QUERY + "&search_mode=preview")
    assert "Load more LOCG results" not in quick.text
    reader.series.assert_awaited_once()
    headers = {"HX-Request": "true", "X-Pullbox-LOCG-More": cursor}
    for _ in range(2):
        result = await authenticated_client.get(QUERY, headers=headers)
        assert "metadata-result-locg-series-101" in result.text
        assert "metadata-result-locg-series-102" in result.text
        assert "Load more LOCG results" not in result.text
    reader.series.assert_awaited_with("Thor by Straczynski", offset=1)
    assert reader.series.await_count == 2
    reader.publications.assert_not_awaited()
    reader.standard_series.assert_not_awaited()


async def test_card_metadata_only_uses_active_search_and_never_changes_add(
    authenticated_client, reader
):

    client = authenticated_client
    row = reader.series.return_value.items[0]
    page = reader.series.return_value
    reader.standard_series.return_value = page.model_copy(
        update={
            "items": (row.model_copy(update={"issue_count": 265}),),
        }
    )
    response = await client.get(QUERY)
    ticket = re.search(r'data-count-ticket="([0-9a-f]{32})"', response.text)[1]
    url = "/htmx/series/locg-counts/" + ticket
    assert (await client.get("/htmx/series/locg-counts/unknown")).json() == {}
    reader.standard_series.assert_not_awaited()
    assert (await client.get(url)).json() == {"108391": 265}
    reader.standard_series.assert_awaited_once_with("Thor")
    assert (await client.get("/htmx/series/locg-cover/123")).status_code == 404
    reader.thumbnail.assert_not_awaited()
    reader.catalog.assert_not_awaited()
    reader.catalog.return_value = CatalogPage(
        series_id=108391, offset=0, total=1, items=(Publication(id=601, title="Thor #1"),)
    )
    preview = await client.get(CATALOG)
    assert preview.json()["issue_count"] == 1
    assert (await client.get(url)).json() == {"108391": 1}
    reader.standard_series.assert_awaited_once()


async def test_unregistered_source_never_falls_through_to_all(authenticated_client):
    page = await authenticated_client.get("/series/add")
    assert "LOCG (experimental)" not in page.text
    assert (await authenticated_client.get(QUERY)).status_code == 422
    assert (
        await authenticated_client.get("/htmx/series/locg-issues?q=Thor&series_id=42")
    ).status_code == 422


async def test_access_switch_hides_search_without_losing_the_reader(authenticated_client, reader):
    client = authenticated_client
    for enabled in (False, True):
        saved = await client.put(
            "/api/v1/config/locg-access", json={"enabled": enabled}, headers=csrf(client)
        )
        assert saved.status_code == 200
        assert ("LOCG (experimental)" in (await client.get("/series/add")).text) is enabled
        if not enabled:
            assert (await client.get(QUERY)).status_code == 422
    reader.series.assert_not_awaited()


async def test_read_only_full_catalog_needs_a_current_selection(
    authenticated_client, reader, sec_db
):
    from pullbox.providers.metadata.locg import CatalogPage, Publication

    url = "/htmx/series/locg-issues?q=Thor+by+Straczynski&series_id=108391"
    assert (await authenticated_client.get(url)).status_code == 409
    reader.catalog.assert_not_awaited()
    search = await authenticated_client.get(QUERY)
    assert "Preview issues" not in search.text
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=2,
        items=(
            Publication(id=601, title="Thor #1"),
            Publication(id=602, title="Thor variant #1", variant_of=601),
        ),
    )
    result = await authenticated_client.get(url)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"].split(", ")
    assert result.json()["issue_count"] == 1 and result.json()["complete"]
    assert [row["title"] for row in result.json()["items"]] == ["Thor #1"]
    assert (await authenticated_client.get(url + "&page=2")).status_code == 409
    reader.catalog.assert_awaited_once_with(108391, 0)
    async with sec_db() as session:
        assert not await session.scalar(select(func.count(Series.id)))
        assert not await session.scalar(select(func.count(SeriesExternalIdentity.id)))


async def test_locg_search_links_only_the_exact_series_and_book(authenticated_client, reader):
    page = reader.series.return_value
    reader.series.return_value = page.model_copy(
        update={"items": (page.items[0].model_copy(update={"slug": "thor"}),)}
    )
    editions = reader.publications.return_value
    reader.publications.return_value = editions.model_copy(
        update={
            "items": tuple(
                item.model_copy(update={"slug": "book-hc"}) if item.id == 108391 else item
                for item in editions.items
            )
        }
    )
    response = await authenticated_client.get(QUERY)
    assert 'href="https://leagueofcomicgeeks.com/comics/series/108391/thor"' in response.text
    assert 'href="https://leagueofcomicgeeks.com/comic/108391/book-hc"' in response.text
    assert "leagueofcomicgeeks.com/comic/9827427" not in response.text
    assert response.text.count('data-add-series-trigger="true"') == 4
    reader.issue_details.assert_not_awaited()


async def test_cached_preview_and_scoped_editions_do_not_create_series(
    authenticated_client, reader, sec_db
):
    quick = await authenticated_client.get(QUERY + "&search_mode=preview")
    assert quick.status_code == 200 and "Quick preview" in quick.text
    assert "Search all results" in quick.text and "cached" in quick.text.lower()
    assert "No matches returned" not in quick.text
    assert "No quick matches were found" not in quick.text
    reader.series.assert_not_awaited()
    full = await authenticated_client.get(QUERY)
    assert full.status_code == 200
    assert "LOCG (experimental)" in full.text
    assert 'id="metadata-result-locg-series-108391"' in full.text
    assert 'id="metadata-result-locg-publication-9827427"' in full.text
    assert 'id="metadata-result-locg-publication-108391"' in full.text
    assert "Omnibus" in full.text and "Trade paperback" in full.text
    assert "8353193" not in full.text and "Thor #1" not in full.text
    assert full.text.count('data-add-series-trigger="true"') == 4
    assert full.text.count('data-series-source="locg"') == 4
    assert "Preview issues" not in full.text and "Show editions" not in full.text
    assert 'text-pb-interactive">4</span>' in full.text
    assert 'id="add-series-count-shown" class="page-dock-status-value">4</strong>' in full.text
    preview = await authenticated_client.get(QUERY + "&search_mode=preview")
    assert "Showing 4 quick matches." in preview.text
    for path in [QUERY + "&sort=title", QUERY.replace("Thor", "THOR") + "&search_mode=preview"]:
        again = await authenticated_client.get(path, headers={"HX-Request": "true"})
        assert "9827427" in again.text
    reader.series.assert_awaited_once_with("Thor by Straczynski")
    reader.publications.assert_awaited_once_with("", 108391)
    async with sec_db() as session:
        assert not await session.scalar(select(func.count(Series.id)))
        assert not await session.scalar(select(func.count(SeriesExternalIdentity.id)))


async def test_spectacular_start_year_finds_all_nineteen_editions(
    authenticated_client, reader, monkeypatch
):
    from pullbox.providers.metadata.locg import PublicationPage, SeriesHit, SeriesPage
    from pullbox.ui import series_routes

    monkeypatch.setattr(series_routes, "ADD_SERIES_PER_PAGE", 50)
    reader.series.return_value = SeriesPage(
        total=3,
        items=(
            SeriesHit(id=106843, title="Peter Parker, The Spectacular Spider-Man", year=1976),
            SeriesHit(id=130706, title="Peter Parker: The Spectacular Spider-Man", year=2017),
            SeriesHit(id=205118, title="Spectacular Spider-Man", year=2026),
        ),
    )
    reader.publications.return_value = PublicationPage(
        series_id=106843,
        total=21,
        items=(
            *(
                Publication(id=i, title=f"Peter Parker, The Spectacular Spider-Man Annual #{i}")
                for i in range(1, 15)
            ),
            Publication(
                id=4625725, title="Peter Parker, The Spectacular Spider-Man Omnibus Vol. 1 HC"
            ),
            Publication(id=1269980, title="Spider-Man: Tombstone TP"),
            Publication(id=1400695, title="Spider-Man: The Death of Jean DeWolff TP"),
            Publication(id=9064277, title="Spider-Man: The Death of Jean DeWolff HC"),
            Publication(id=7923843, title="The Amazing Spider-Man: The Death of Jean DeWolff TP"),
            Publication(id=9131939, title="Omnibus HC", variant_of=4625725),
            Publication(id=1491481, title="DeWolff HC", variant_of=9064277),
        ),
    )
    url = "/series/add?source=locg&q=Spectacular+Spider-Man+(1976)"
    for suffix in ["", "&sort=title", "&search_mode=preview"]:
        response = await authenticated_client.get(url + suffix)
        assert response.text.count('data-add-series-trigger="true"') == 22
        assert response.text.count('data-locg-parent="106843"') == 20
        for key in [1269980, 1400695, 9064277, 7923843]:
            assert f'data-locg-publication="{key}"' in response.text
        assert "9131939" not in response.text and "1491481" not in response.text
    reader.series.assert_awaited_once_with("Spectacular Spider-Man")
    reader.publications.assert_awaited_once_with("", 106843)
    reader.catalog.assert_not_awaited()


async def test_live_ownership_only_marks_parent_even_when_publication_has_same_id(
    authenticated_client, reader, sec_db
):
    await authenticated_client.get(QUERY)
    async with sec_db() as session:
        series = Series(title="Thor", sort_title="Thor")
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.LOCG,
                external_id="108391",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        await session.commit()
    result = await authenticated_client.get(QUERY, headers={"HX-Request": "true"})
    assert result.text.count('data-testid="add-series-existing-title-link"') == 1
    assert "metadata-result-locg-publication-108391" in result.text
    reader.series.assert_awaited_once()


@pytest.mark.parametrize("edition_first", [True, False])
async def test_publication_and_series_are_independent_even_with_same_id(
    authenticated_client, reader, managed, sec_db, edition_first
):
    client = authenticated_client
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=2,
        items=(
            Publication(id=777, title="Thor #1"),
            Publication(id=108391, title="An unrelated book HC"),
        ),
    )
    await client.get(QUERY)
    base = {"q": "Thor by Straczynski", "series_id": "108391"}
    for edition in [edition_first, not edition_first]:
        url = CATALOG + ("&publication_id=108391" if edition else "")
        info = (await client.get(url)).json()
        assert info["issue_count"] == 1 and info["title"] == (
            "An unrelated book HC" if edition else "Thor"
        )
        body = {**base, "token": info["add"]["token"]}
        if edition:
            body["publication_id"] = "108391"
            wrong = {**body, "publication_id": "9827427"}
            assert (await client.post(ADD, json=wrong, headers=csrf(client))).status_code == 409
        result = await client.post(ADD, json=body, headers=csrf(client))
        assert result.status_code == 201, result.text
        assert (await client.post(ADD, json=body, headers=csrf(client))).status_code == 409
        page = await client.get(QUERY)
        assert page.text.count('data-testid="add-series-existing-title-link"') == (
            1 if edition == edition_first else 2
        )
        if edition_first and edition:
            reader.catalog.assert_not_awaited()
            async with sec_db() as session:
                assert not await session.scalar(select(SeriesExternalIdentity.id))
    async with sec_db() as session:
        from pullbox.models.series import SeriesType

        parent = (await session.scalars(select(SeriesExternalIdentity))).one()
        collection = (
            await session.scalars(select(Series).where(Series.id != parent.series_id))
        ).one()
        assert parent.external_id == "108391"
        assert (
            collection.parent_series_id == parent.series_id
            and collection.series_type == SeriesType.HARDCOVER
        )
        assert set(await session.scalars(select(IssueExternalIdentity.external_id))) == {
            "777",
            "108391",
        }
    reader.catalog.assert_awaited_once()
    reader.publications.assert_awaited_once()


async def test_add_annual_keeps_designation_and_never_promotes_a_variant(
    authenticated_client, reader, managed, sec_db
):
    from pullbox.providers.metadata.locg import PublicationPage

    page = reader.series.return_value
    reader.series.return_value = page.model_copy(
        update={"items": (page.items[0].model_copy(update={"slug": "thor"}),)}
    )
    reader.publications.return_value = PublicationPage(
        series_id=108391,
        total=3,
        items=(
            Publication(id=10, title="Thor Annual #14", year=1994, store_date=date(1994, 5, 1)),
            Publication(id=11, title="Thor Annual #14", variant_of=10, store_date=date(1994, 6, 1)),
            Publication(id=12, title="Thor #3"),
        ),
    )
    client = authenticated_client
    await client.get(QUERY)
    for key in [11, 12, 999]:
        assert (await client.get(CATALOG + f"&publication_id={key}")).status_code == 409
    preview = (await client.get(CATALOG + "&publication_id=10")).json()
    body = {
        "q": "Thor by Straczynski",
        "series_id": "108391",
        "publication_id": "10",
        "token": preview["add"]["token"],
    }
    assert (await client.post(ADD, json=body, headers=csrf(client))).status_code == 201
    async with sec_db() as session:
        issue = (await session.scalars(select(Issue))).one()
        assert issue.issue_number_text == "14" and issue.issue_type.value == "annual"
        assert issue.store_date == date(1994, 5, 1) and issue.release_date is None
        baseline = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, issue.id)
        assert baseline and baseline.snapshot.values.store_date == date(1994, 5, 1)
        assert [ref.external_id for ref in baseline.snapshot.identities] == ["10"]
        assert (await session.scalars(select(Series))).one().year_start == 1994
    assert [call[0] for call in reader.mock_calls] == ["series", "publications"]


async def test_editions_sort_and_paginate_as_independent_results(
    authenticated_client, reader, monkeypatch
):
    from pullbox.ui import series_routes

    monkeypatch.setattr(series_routes, "ADD_SERIES_PER_PAGE", 1)
    ids = set()
    for page in range(1, 5):
        result = await authenticated_client.get(f"{QUERY}&sort=title&page={page}")
        assert 'text-pb-interactive">4</span>' in result.text
        assert (
            'id="add-series-count-shown" class="page-dock-status-value">1</strong>' in result.text
        )
        assert result.text.count('data-testid="add-series-result-card"') == 1
        ids.update(
            key
            for key in [
                "series-108391",
                "publication-108391",
                "publication-9827427",
                "publication-5298382",
            ]
            if "metadata-result-locg-" + key in result.text
        )
    assert len(ids) == 4
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once()


async def test_failed_lookup_leaves_parent_and_other_sources_available(
    authenticated_client, reader, monkeypatch
):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.schemas.metadata_sources import (
        ProviderSeriesRead,
        SeriesDiscoveryRead,
        SourceOutcome,
        SourceStatus,
    )
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    reader.publications.side_effect = TimeoutError("private diagnostic must not appear")
    other = MetadataSource.METRON_API
    native = AsyncMock(
        return_value=SeriesDiscoveryRead(
            results=[
                ProviderSeriesRead(
                    source=other,
                    identity_namespace=other.identity_namespace,
                    external_id="42",
                    title="Metron match",
                )
            ],
            sources=[SourceOutcome(source=other, status=SourceStatus.OK)],
        )
    )
    monkeypatch.setattr(MetadataSourceRegistry, "discover_all", native)
    response = await authenticated_client.get(QUERY.replace("source=locg", "source=all"))
    assert "Metron match" in response.text and 'data-series-source="metron_api"' in response.text
    assert "metadata-result-locg-series-108391" in response.text
    assert "LOCG editions" in response.text and "private diagnostic" not in response.text
    await authenticated_client.get(QUERY)
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once()
    native.assert_awaited_once()


async def test_cache_only_switch_does_not_search_or_report_no_matches(authenticated_client, reader):
    switch = await authenticated_client.get(
        QUERY, headers={"HX-Request": "true", "X-Pullbox-Local-Results": "1"}
    )
    assert "No cached LOCG results" in switch.text
    assert "No matches returned" not in switch.text
    reader.series.assert_not_awaited()
    reader.series.side_effect = TimeoutError("private failure")
    result = await authenticated_client.get(QUERY)
    assert "LOCG search is unavailable" in result.text
    assert "No matches returned" not in result.text and "private failure" not in result.text

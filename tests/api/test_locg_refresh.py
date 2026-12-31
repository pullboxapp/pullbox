"""Interactive refresh only: verified LOCG issues and complete series catalogs."""

from datetime import date
from unittest.mock import call

import pytest
from sqlalchemy import select, update

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
    SeriesOverview,
    SeriesPage,
)
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from tests.api.test_locg_editor import linked as linked
from tests.api.test_metadata_sources_api import csrf, policy

pytest_plugins = ["conftest_security"]
DAY = date(2026, 3, 11)


@pytest.fixture
async def book(linked, sec_db):
    reader, editor = linked
    iid = int(editor.split("/")[4])
    async with sec_db.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        series = await db.get(Series, sid)
        series.issue_count = 1
        series.monitored = False
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=178012, title="Absolute Batman", publisher="DC", year=2024),),
        total=1,
    )
    return reader, sid, iid


async def refresh(client, sid):
    return await client.post(f"/api/v1/series/{sid}/refresh", headers=csrf(client))


async def refresh_issue(client, iid):
    return await client.post(f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(client))


async def test_direct_series_profile_supplies_editor_and_inheritance(
    book, authenticated_client, sec_db
):
    from pullbox.services.locg_enrichment import read_cached
    from pullbox.services.metadata_issue_labels import read_labels

    reader, sid, iid = book
    async with sec_db.begin() as db:
        link = await db.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        link.resource_url = "https://leagueofcomicgeeks.com/comics/series/178012/absolute-batman"
    reader.series_details.return_value = SeriesHit(
        id=178012,
        title="Absolute Batman",
        slug="absolute-batman",
        publisher="DC",
        year=2024,
        overview=SeriesOverview(
            description="A real synopsis.",
            genres="Crime\nMystery",
            keywords="Pixel Age",
            language="en",
            archive_format="Limited Series",
        ),
    )
    response = await refresh(authenticated_client, sid)
    assert response.status_code == 200, response.text
    reader.series.assert_not_awaited()
    reader.series_details.assert_awaited_once_with(178012, "absolute-batman")
    reader.issue_details.assert_not_awaited()
    # A later search-only match cannot replace the complete Overview.
    from pullbox.services.locg_series_editor import remember_selection

    async with sec_db.begin() as db:
        await remember_selection(db, sid, reader.series.return_value.items[0])
    series = (await authenticated_client.get(f"/api/v1/series/{sid}")).json()["classification"]
    child = (await authenticated_client.get(f"/api/v1/issues/{iid}")).json()["classification"]
    assert series["publishing_format"] == child["publishing_format"] == "limited_series"
    assert "publishing_format" in child["inherited"]
    assert series["sources"]["publishing_format"] == "locg"
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.description == "A real synopsis."
        assert state.series.values.genres == ("Crime", "Mystery")
        assert state.series.values.keywords == ("Pixel Age",)
        assert state.series.values.archive_format == "Limited Series"
        assert state.series.values.language == "en"
        assert not await read_labels(db, [iid], series=False)
        evidence = await read_cached(
            db, state, {0: frozenset({"genres", "keywords", "description"}), iid: frozenset()}
        )
        assert evidence[0]["keywords"][1] == ("Pixel Age",)
    url = f"/api/v1/series/{sid}/metadata-editor/sources"
    for result in (
        await authenticated_client.get(url),
        await authenticated_client.post(url, json={}, headers=csrf(authenticated_client)),
    ):
        provider = next(row for row in result.json()["sources"] if row["source"] == "locg")
        assert provider["values"]["genres"] == "Crime\nMystery"
        assert provider["proofs"]["description"]
    reader.series_details.assert_awaited_once()
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    issue = (await authenticated_client.get(url)).json()
    assert not issue["values"]["genres"]
    inherited = {"keywords": "Pixel Age", "publication_type": "Single Issue"}
    assert issue["inherited_values"] == {**inherited, "genres": "Crime\nMystery"}
    for value, locked in (("Horror", False), ("", True)):
        result = await authenticated_client.patch(
            url,
            headers=csrf(authenticated_client),
            json={
                "library_revision": issue["revision"],
                "edits": {
                    "genres": {
                        "source": "custom" if value else "clear",
                        "value": value or None,
                        "protect": locked,
                    }
                },
            },
        )
        assert result.status_code == 200, result.text
        issue = (await authenticated_client.get(url)).json()
        assert issue["values"]["genres"] == value
        assert issue["inherited_values"] == inherited


@pytest.mark.parametrize(
    "story_title,series_sync",
    [("The Black Angel Statue", True), ("The Back Seat Killer", False), ("Unhappy Endings", True)],
)
async def test_single_story_title_fills_blank_and_is_a_cached_editor_choice(
    book, sec_db, sec_app, authenticated_client, story_title, series_sync
):
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    reader, sid, iid = book
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).title = None
    reader.issue_details.return_value = detail(
        '<section id="stories">'
        + story(1, "Story", "Keres").replace("Part 1", story_title)
        + story(2, "Story Excerpt", "Other")
        + story(3, "Back Matter", "Credits")
        + "</section>"
    )
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db,
            iid,
            gcd_api_enabled=False,
            series_sync=series_sync,
            locg=sec_app.state.locg_discovery,
        )
        await db.commit()
    async with sec_db() as db:
        saved = (await read_series_refresh_state(db, sid)).issues[0]
        assert saved.values.title == story_title
        assert saved.values.story_titles == (story_title,)
    editor = f"/api/v1/issues/{iid}/metadata-editor"
    row = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert row["values"]["title"] == story_title
    assert row["field_labels"]["title"] == "LOCG (story title)"
    assert row["proofs"]["title"]
    saved = (await authenticated_client.get(editor + "/library")).json()
    assert saved["source_labels"]["title"] == "LOCG"
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("text_first", [True, False])
async def test_comic_title_survives_accompanying_text_story(
    book, sec_db, sec_app, authenticated_client, text_first
):
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    reader, sid, iid = book
    comic = "Chapter 1: Road/Kill"
    prose = "Oilfield Graveyard: Tales of the Wildcatter Myth"
    panels = [
        story(1, "Text Story", "Other").replace("Part 1", prose),
        story(2, "Story", "Hero").replace("Part 2", comic),
    ]
    if not text_first:
        panels.reverse()
    reader.issue_details.return_value = detail(
        '<section id="stories">' + "".join(panels) + "</section>"
    )
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).title = None
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db, iid, gcd_api_enabled=False, locg=sec_app.state.locg_discovery
        )
        await db.commit()
        saved = (await read_series_refresh_state(db, sid)).issues[0]
        from pullbox.models import IssueContent

        assert saved.values.story_titles == (comic,)
        contents = await db.scalars(select(IssueContent).where(IssueContent.issue_id == iid))
        assert {(c.title, c.content_type, c.content_kind) for c in contents} == {
            (prose, "Text Story", "supplement"),
            (comic, "Story", "story"),
        }
        assert saved.values.title == comic
    url = f"/api/v1/issues/{iid}/metadata-editor/sources"
    row = (await authenticated_client.get(url)).json()["sources"][0]
    assert row["values"]["title"] == comic
    assert row["field_labels"]["title"] == "LOCG (story title)"
    assert row["proofs"]["title"]
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("series_sync", [False, True])
async def test_unclassified_entries_prevent_a_reprint_naming_the_issue(
    book, sec_db, sec_app, authenticated_client, series_sync
):
    from pullbox.models import IssueContent
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    reader, sid, iid = book
    panels = "".join(
        story(i, "Unknown", "Other").replace(f"Part {i}", "Untitled") for i in range(1, 5)
    )
    panels += (
        story(5, "Story", "Elektra")
        .replace("Part 5", "Elektra")
        .replace("</summary>", '<a href="/comic/2668624/elektra">Reprint</a></summary>')
    )
    reader.issue_details.return_value = detail(f'<section id="stories">{panels}</section>')
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).title = None
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db,
            iid,
            gcd_api_enabled=False,
            series_sync=series_sync,
            locg=sec_app.state.locg_discovery,
        )
        await db.commit()
        saved = (await read_series_refresh_state(db, sid)).issues[0]
        assert saved.values.title is None
        rows = await db.scalars(
            select(IssueContent)
            .where(IssueContent.issue_id == iid)
            .order_by(IssueContent.sequence_number)
        )
        assert [(r.content_kind, r.title) for r in rows] == [("unclassified", "Untitled")] * 4 + [
            ("story", "Elektra")
        ]
    data = (await authenticated_client.get(f"/api/v1/issues/{iid}/metadata-editor/sources")).json()
    locg = next(row for row in data["sources"] if row["source"] == "locg")
    assert "title" not in locg["values"] and "title" not in locg["proofs"]
    reader.issue_details.assert_awaited_once()


async def test_story_title_never_outranks_explicit_title_even_on_later_refresh(
    mixed, sec_db, sec_app, authenticated_client, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail
    from tests.unit.test_metadata_source_reads import issue_row

    reader, _, iid = mixed
    await set_locg_priority(authenticated_client)
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).title = None
    reader.issue_details.return_value = detail(
        '<section id="stories">' + story(1, "Story", "Keres") + "</section>"
    )
    metron = AsyncMock()
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    for title in (None, "Published title", "Published title"):
        metron.return_value = MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(issue_number_text="18", issue_number_key="18", title=title),
        )
        async with sec_db() as db:
            await refresh_issue_from_sources(
                db, iid, gcd_api_enabled=False, locg=sec_app.state.locg_discovery
            )
            await db.commit()
            assert (await db.get(Issue, iid)).title == (title or "Part 1")


async def test_verified_index_survives_repeat_refresh_without_changing_ownership(
    book, authenticated_client, sec_db
):
    from pullbox.models import (
        ContentAppearance,
        ContentCredit,
        IssueContent,
        IssueCoverListing,
        IssueEdition,
    )
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    reader, sid, iid = book
    reader.issue_details.return_value = detail(
        '<section id="stories">'
        + story(1, "Story", "Brainiac 419,732")
        + story(2, "Story Excerpt", "Batman", 1)
        + "</section>"
        '<div class="variant-cover-list"><details><summary>Reprints</summary>'
        '<a href="/comic/1511525/absolute-batman-18?variant=1511526">'
        '<img alt="2nd Printing"></a></details></div>'
    )
    client = authenticated_client
    for _ in range(2):
        response = await refresh_issue(client, iid)
        assert response.status_code == 200, response.text
    async with sec_db() as db:
        assert len((await db.scalars(select(IssueContent))).all()) == 2
        assert len((await db.scalars(select(ContentCredit))).all()) == 2
        assert len((await db.scalars(select(ContentAppearance))).all()) == 4
        assert (await db.scalars(select(IssueCoverListing.external_id))).all() == ["1511526"]
        assert not await db.scalar(select(IssueEdition))
        saved = (await read_series_refresh_state(db, sid)).issues
        assert len(saved) == 1 and saved[0].values.characters == ("Brainiac 419,732",)
        assert saved[0].values.story_titles == ("Part 1",)
        assert saved[0].values.title == "Keep me"
    url = "/api/v1/issues/by-character?source=locg&character_id="
    assert (await client.get(url + "1")).json() == [iid]
    assert (await client.get(url + "2")).json() == []
    assert (await client.get(url + "2&include_supplemental=true")).json() == [iid]


def pages(reader):
    reader.spacing_remaining = 24
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=178012,
            offset=0,
            total=4,
            more=True,
            items=(
                Publication(id=1511525, title="Absolute Batman #18", store_date=DAY),
                Publication(id=1511526, title="Absolute Batman #18", variant_of=1511525),
            ),
        ),
        CatalogPage(
            series_id=178012,
            offset=2,
            total=4,
            items=(
                Publication(
                    id=19,
                    title="Absolute Batman #19",
                    slug="batman-19",
                    store_date=date(2026, 4, 8),
                ),
                Publication(id=20, title="Absolute Batman Annual #1"),
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("series_type", "issue_type", "title"),
    [
        (SeriesType.ONE_SHOT, IssueType.ISSUE, "Absolute Batman #1"),
        (SeriesType.ONE_SHOT, IssueType.ONE_SHOT, "Absolute Batman #1"),
        (SeriesType.ANNUAL, IssueType.ANNUAL, "Absolute Batman Annual #1"),
        (SeriesType.TPB, IssueType.TPB, "Absolute Batman TPB"),
        (SeriesType.OMNIBUS, IssueType.OMNIBUS, "Absolute Batman Omnibus HC"),
        (SeriesType.GRAPHIC_NOVEL, IssueType.GN, "Absolute Batman GN #1"),
        (SeriesType.GRAPHIC_NOVEL, IssueType.OGN, "Absolute Batman OGN #1"),
        (SeriesType.HARDCOVER, IssueType.HC, "Absolute Batman HC"),
        (SeriesType.SPECIAL, IssueType.SPECIAL, "Absolute Batman Special #1"),
        (SeriesType.DELUXE, IssueType.DELUXE, "Absolute Batman Deluxe #1"),
        (SeriesType.COMPENDIUM, IssueType.COMPENDIUM, "Absolute Batman Compendium #1"),
        (SeriesType.VOLUME, IssueType.VOLUME, "Absolute Batman Volume #1"),
        (SeriesType.STANDARD, IssueType.OMNIBUS, "Absolute Batman #1"),
    ],
)
@pytest.mark.parametrize("case", ["exact", "extra", "extra_edition", "different", "renumbered"])
async def test_linked_standalone_refresh_checks_the_single_primary_without_extension(
    book, authenticated_client, sec_db, case, series_type, issue_type, title
):
    reader, sid, iid = book
    async with sec_db.begin() as db:
        (await db.get(Series, sid)).series_type = series_type
        member = await db.get(Issue, iid)
        member.issue_type = issue_type
        member.issue_number, member.issue_number_text = 1, "1"
        link = await db.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        link.resource_url = "https://leagueofcomicgeeks.com/comics/series/178012/absolute-batman"
    reader.series_details.return_value = SeriesHit(
        id=178012,
        title="Absolute Batman",
        slug="absolute-batman",
        overview=SeriesOverview(genres="Mystery", keywords="Pixel Age"),
    )
    base = 999 if case == "different" else 1511525
    rows = [
        Publication(id=1511526, title="Absolute Batman #1 Cover B", variant_of=base),
        Publication(
            id=base,
            title=title.removesuffix(" #1") + " #2" if case == "renumbered" else title,
            slug="absolute-batman-1",
            store_date=DAY,
        ),
    ]
    if case == "extra":
        rows.append(Publication(id=1000, title="Absolute Batman #2"))
    if case == "extra_edition":
        rows.append(Publication(id=1000, title="Absolute Batman TPB"))
    reader.catalog.return_value = CatalogPage(
        series_id=178012, offset=0, total=len(rows), items=tuple(rows)
    )
    response = await refresh(authenticated_client, sid)
    if case == "exact":
        assert response.status_code == 200, response.text
        assert response.json()["notices"] == []
    else:
        assert response.status_code == 409, response.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.series_type == series_type
        if case == "exact":
            reader.series_details.assert_awaited_once_with(178012, "absolute-batman")
            assert state.series.values.genres == ("Mystery",)
            assert state.series.values.keywords == ("Pixel Age",)
        else:
            reader.series_details.assert_not_awaited()
            assert not state.series.values.genres and not state.series.values.keywords
        assert (await db.get(Issue, iid)).issue_type == issue_type
        assert len(state.issues) == 1
        issue = state.issues[0]
        assert issue.local_id == iid and issue.values.issue_number_text == "1"
        assert issue.identities[0].external_id == "1511525"
        assert issue.values.store_date == (DAY if case == "exact" else None)
    reader.catalog.assert_awaited_once_with(178012, 0)
    reader.issue_details.assert_not_awaited()


async def test_verified_issue_binding_does_not_change_library_edition(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    reader.issue_details.return_value = IssueDetails(
        edition_format="Trade Paperback", cover_type="Perfect Bound"
    )
    response = await refresh_issue(authenticated_client, iid)
    assert response.is_success, response.text
    page = (await authenticated_client.get(f"/api/v1/issues/{iid}")).json()
    assert page["classification"]["binding"] == "trade_paperback"
    assert page["classification"]["construction"] == "perfect_bound"
    assert page["classification"]["sources"]["binding"] == "locg"
    async with sec_db() as session:
        state = await read_series_refresh_state(session, sid)
        assert state.issues[0].values.edition_format is None
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("verified_series", [False, True])
async def test_standalone_needs_both_verified_links_before_requesting_a_catalog(
    book, sec_db, verified_series
):
    from pullbox.services.locg_catalog_refresh import read_catalog

    reader, sid, iid = book
    async with sec_db.begin() as db:
        (await db.get(Series, sid)).series_type = SeriesType.ANNUAL
        (await db.get(Issue, iid)).issue_type = IssueType.ANNUAL
        if verified_series:
            await db.execute(
                update(IssueExternalIdentity)
                .where(IssueExternalIdentity.issue_id == iid)
                .values(verification_state="stale")
            )
        else:
            parent = await db.scalar(
                select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
            )
            await db.delete(parent)
        await db.flush()
        state = await read_series_refresh_state(db, sid)
    catalog, notice = await read_catalog(LocgDiscovery(reader), state)
    assert catalog is None
    if verified_series:
        assert "single verified issue" in notice
    else:
        assert notice is None
    assert not reader.mock_calls


async def test_refresh_resumes_catalog_before_refreshing_metadata(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    pages(reader)
    url = f"/api/v1/series/{sid}/refresh"
    headers = {**csrf(authenticated_client), "X-Pullbox-Catalog-Steps": "1"}
    result = await authenticated_client.post(url, headers=headers)
    assert result.status_code == 202
    progress = result.json()["catalog_progress"]
    assert progress["wait_seconds"] == 24
    assert (progress["checked"], progress["total"], progress["parent_id"]) == (2, 4, "178012")
    reader.catalog.assert_awaited_once_with(178012, 0)
    reader.series.assert_not_awaited()
    async with sec_db() as db:
        assert (await db.get(Series, sid)).issue_count == 1
        assert (await db.get(Issue, iid)).store_date is None
    result = await authenticated_client.post(url, headers=headers)
    assert result.status_code == 200 and result.json()["issue_count"] == 2
    assert reader.catalog.await_args_list == [call(178012, 0), call(178012, 2)]
    reader.series.assert_awaited_once()
    reader.issue_details.assert_not_awaited()


async def test_refresh_complete_catalog_is_idempotent_without_issue_requests(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    for _ in range(2):
        pages(reader)
        result = await refresh(authenticated_client, sid)
        assert result.status_code == 200, result.text
        assert result.json()["issue_count"] == 2
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.publisher == "DC Comics"
        assert state.series.values.year_start == 2024
        from pullbox.models.metadata_identity import SeriesProviderObservation

        comparison = (await db.scalars(select(SeriesProviderObservation))).one()
        assert comparison.external_id == "178012"
        assert comparison.values_json["hit"]["title"] == "Absolute Batman"
        original = await db.get(Issue, iid)
        assert original.store_date == DAY and original.status == IssueStatus.OWNED
        assert original.title == "Keep me"
        new = (await db.scalars(select(Issue).where(Issue.series_id == sid, Issue.id != iid))).one()
        assert (new.issue_number_text, new.status) == ("19", IssueStatus.SKIPPED)
        assert new.store_date == date(2026, 4, 8)
        identity = (
            await db.scalars(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == new.id)
            )
        ).one()
        assert identity.external_id == "19" and identity.verification_state == "verified"
        assert identity.resource_url.endswith("/comic/19/batman-19")
    reader.issue_details.assert_not_awaited()
    assert reader.catalog.await_args_list == [call(178012, 0), call(178012, 2)] * 2
    assert reader.series.await_count == 2


async def test_issue_refresh_checks_upstream_even_with_a_cached_verified_pair(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    url = f"/api/v1/issues/{iid}/metadata-links"
    assert (await authenticated_client.get(url)).json()["can_refresh"]
    for _ in range(2):
        result = await refresh_issue(authenticated_client, iid)
        assert result.status_code == 200, result.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        member = state.issues[0]
        assert member.values.page_count == 28 and member.values.store_date == DAY
        assert (
            member.values.title == "Keep me"
            and (await db.get(Issue, iid)).status == IssueStatus.OWNED
        )
        assert {o.field for o in member.baseline.origins if o.copied_from == "locg"} == {
            "store_date",
            "page_count",
        }
    assert reader.issue_details.await_count == 2
    reader.series.assert_not_awaited()


async def protect_relationships(client, iid):
    endpoint = f"/api/v1/issues/{iid}/metadata-editor/library"
    revision = (await client.get(endpoint)).json()["revision"]
    response = await client.patch(
        endpoint,
        headers=csrf(client),
        json={
            "library_revision": revision,
            "edits": {
                "credits": {"source": "custom", "value": "Local | writer", "protect": True},
                "characters": {"source": "clear", "protect": True},
            },
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("queued", [True, False])
async def test_complete_issue_still_gets_editor_details_without_overwriting_values(
    book, authenticated_client, sec_db, series_run, queued
):
    reader, _, iid = book
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.page_count = 48
        issue.store_date = DAY
        issue.description = "My summary"
    await protect_relationships(authenticated_client, iid)
    reader.issue_details.return_value = IssueDetails(
        price="$4.99", page_count=28, description="Alternative", characters=("Batman",)
    )
    if queued:
        assert not (await series_run()).review
    else:
        result = await refresh_issue(authenticated_client, iid)
        assert result.status_code == 200, result.text
    editor = f"/api/v1/issues/{iid}/metadata-editor"
    row = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert row["values"]["page_count"] == "28"
    assert row["values"]["characters"] == "Batman"
    assert row["price_options"]
    saved = (await authenticated_client.get(editor + "/library")).json()
    assert saved["values"]["page_count"] == "48"
    assert saved["values"]["description"] == "My summary"
    assert not saved["values"].get("characters") and not saved["values"].get("prices")
    if queued:
        # A repeated series comparison can reuse the verified observation after a restart.
        async with sec_db() as db:
            await refresh_issue_from_sources(
                db, iid, gcd_api_enabled=False, locg=LocgDiscovery(reader), series_sync=True
            )
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("missing", ["credits", "characters"])
async def test_issue_refresh_checks_missing_relationships_with_complete_scalar_data(
    book, authenticated_client, sec_db, missing
):
    reader, sid, iid = book
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.description, issue.page_count, issue.store_date = "Existing", 32, DAY
    endpoint = f"/api/v1/issues/{iid}/metadata-editor/library"
    keep = "characters" if missing == "credits" else "credits"
    response = await authenticated_client.patch(
        endpoint,
        headers=csrf(authenticated_client),
        json={
            "library_revision": (await authenticated_client.get(endpoint)).json()["revision"],
            "edits": {keep: {"source": "clear", "protect": True}},
        },
    )
    assert response.status_code == 200, response.text
    reader.issue_details.return_value = IssueDetails.model_validate(
        {
            "characters": ["Jo"],
            "universes": [{"name": "Other Earth"}],
            "credits": [{"name": "Test Creator", "role": "writer"}],
            "page_count": 24,
        }
    )
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 200, result.text
    reader.issue_details.assert_awaited_once()
    async with sec_db() as db:
        item = (await read_series_refresh_state(db, sid)).issues[0]
        assert getattr(item.values, missing) and not getattr(item.values, keep)
        assert not item.values.universes and item.values.page_count == 32
        assert any(o.field == keep and o.user_override for o in item.baseline.origins)


async def test_denied_issue_refresh_never_falls_back_to_expired_comparison(
    book, authenticated_client, sec_db, sec_app
):
    from datetime import UTC, datetime, timedelta

    from pullbox.models.metadata_identity import IssueProviderObservation
    from pullbox.providers.metadata.locg import LocgDeniedError
    from tests.api.test_locg_editor import fetch

    reader, _, iid = book
    editor = f"/api/v1/issues/{iid}/metadata-editor"
    assert (await fetch(authenticated_client, editor))["values"]["page_count"] == "28"
    async with sec_db.begin() as db:
        old = await db.scalar(select(IssueProviderObservation))
        old.checked_at = datetime.now(UTC) - timedelta(days=31)
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    reader.issue_details.side_effect = LocgDeniedError(403, "LOCG returned HTTP 403.")
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "403" in result.text, result.text
    async with sec_db() as db:
        issue = await db.get(Issue, iid)
        assert issue.page_count is None and issue.store_date is None


@pytest.mark.parametrize(
    "problem", ["paused", "missing", "renumbered", "duplicate", "unlinked", "stale"]
)
async def test_incomplete_or_inconsistent_series_never_appends(
    book, authenticated_client, sec_db, problem
):
    reader, sid, iid = book
    pages(reader)
    first, last = list(reader.catalog.side_effect)
    if problem == "unlinked":
        async with sec_db.begin() as db:
            await db.execute(
                update(IssueExternalIdentity)
                .where(IssueExternalIdentity.issue_id == iid)
                .values(verification_state="stale")
            )
    if problem == "stale":

        async def changed(parent, offset):
            if offset:
                async with sec_db.begin() as db:
                    (await db.get(Issue, iid)).title = "Changed while loading"
            return last if offset else first

        reader.catalog.side_effect = changed
    elif problem == "paused":
        reader.catalog.side_effect = [first, LocgPausedError(450)]
    else:
        current = first.items[0]
        if problem == "renumbered":
            current = current.model_copy(update={"title": "Absolute Batman #17"})
        if problem == "duplicate":
            current = current.model_copy(update={"title": "Absolute Batman #19"})
        if problem == "missing":
            current = current.model_copy(update={"id": 901})
        reader.catalog.side_effect = [
            first.model_copy(
                update={
                    "items": (current, first.items[1].model_copy(update={"variant_of": current.id}))
                }
            ),
            last,
        ]
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 409, result.text
    assert "LOCG" in result.text or "changed" in result.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 1 and state.series.values.publisher is None
        assert state.issues[0].values.store_date is None
    reader.issue_details.assert_not_awaited()


async def test_disabled_reader_never_uses_locg(book, authenticated_client, sec_app):
    reader, sid, iid = book
    sec_app.state.locg_discovery = None
    url = f"/api/v1/issues/{iid}/metadata-links"
    assert not (await authenticated_client.get(url)).json()["can_refresh"]
    assert (await refresh(authenticated_client, sid)).status_code == 409
    assert (await refresh_issue(authenticated_client, iid)).status_code == 409
    assert not reader.mock_calls


async def test_scheduled_locg_requires_opt_in_and_reuses_verified_pages(
    book, sec_db, sec_app, monkeypatch
):
    from unittest.mock import MagicMock

    from pullbox.models.config import SystemConfig
    from pullbox.tasks import metadata_task

    reader, sid, _ = book
    monkeypatch.setattr(metadata_task, "get_session_factory", lambda: sec_db)
    from pullbox.core.metadata_scheduling import in_background_sync

    async def catalog(*args, **kwargs):
        assert in_background_sync()
        return reader.catalog.return_value

    reader.catalog.side_effect = catalog
    monkeypatch.setattr(metadata_task, "_locg", sec_app.state.locg_discovery)
    monkeypatch.setattr("pullbox.tasks.metadata_sweep_state.get_scheduler", MagicMock())
    async with sec_db.begin() as db:
        (await db.get(Series, sid)).monitored = True
    result = await metadata_task.sync_new_issues()
    assert result.status == "completed" and "skipped" in result.summary
    assert not reader.mock_calls
    async with sec_db.begin() as db:
        db.add(SystemConfig(key="metadata_scheduled_locg_live", value="true", value_type="bool"))
    result = await metadata_task.sync_new_issues()
    assert result.status == "completed"
    reader.catalog.assert_awaited_once()
    reader.issue_details.assert_not_awaited()
    reader.reset_mock()
    async with sec_db.begin() as db:
        (await db.get(SystemConfig, "metadata_scheduled_locg_live")).value = "false"
    result = await metadata_task.sync_new_issues()
    assert result.status == "completed" and "skipped" not in result.summary
    assert not reader.mock_calls


async def test_scheduled_locg_timed_pause_keeps_deadline(book, sec_db, sec_app, monkeypatch):
    from unittest.mock import MagicMock

    from pullbox.models.config import SystemConfig
    from pullbox.providers.metadata.locg import LocgPausedError
    from pullbox.tasks import metadata_task
    from pullbox.tasks.metadata_sweep_state import load_sweep

    reader, sid, _ = book
    reader.catalog.side_effect = LocgPausedError(600, hourly=True)
    monkeypatch.setattr(metadata_task, "get_session_factory", lambda: sec_db)
    monkeypatch.setattr(metadata_task, "_locg", sec_app.state.locg_discovery)
    monkeypatch.setattr("pullbox.tasks.metadata_sweep_state.get_scheduler", MagicMock())
    async with sec_db.begin() as db:
        (await db.get(Series, sid)).monitored = True
        db.add(SystemConfig(key="metadata_scheduled_locg_live", value="true", value_type="bool"))
    assert (await metadata_task.sync_new_issues()).status == "waiting"
    async with sec_db() as db:
        state = await load_sweep(db, "sync_new_issues")
        assert state.retry_at >= state.started_at + 600
        assert not state.exceptions
    assert (await metadata_task.sync_new_issues()).status == "waiting"
    reader.catalog.assert_awaited_once()


async def test_noninteractive_calls_never_request_locg(
    book, sec_db, unauthenticated_client, sec_api_key
):
    from pullbox.services.metadata_scheduled_refresh import refresh_scheduled_series
    from pullbox.services.metadata_series_refresh import SeriesRefreshError

    reader, sid, _ = book
    result = await unauthenticated_client.post(
        f"/api/v1/series/{sid}/refresh", headers={"X-API-Key": sec_api_key}
    )
    assert result.status_code == 409, result.text
    async with sec_db() as db:
        with pytest.raises(SeriesRefreshError, match="complete issue catalog"):
            await refresh_scheduled_series(db, sid)
    assert not reader.mock_calls


async def test_equal_number_is_not_a_link_and_never_duplicates(book, authenticated_client, sec_db):
    reader, sid, _ = book
    pages(reader)
    async with sec_db.begin() as db:
        db.add(Issue(series_id=sid, issue_number=19, issue_number_text="19", title="My issue"))
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 200, result.text
    assert "#19" in str(result.json()["notices"])
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 2
        same = next(i for i in state.issues if i.values.issue_number_text == "19")
        assert (
            not same.identities and same.values.title == "My issue" and not same.values.store_date
        )
    reader.issue_details.assert_not_awaited()


@pytest.mark.parametrize("prior", ["verified_sibling", "series_only"])
async def test_refresh_links_existing_from_complete_catalog_once(
    book, authenticated_client, sec_db, prior
):
    from sqlalchemy import delete

    reader, sid, iid = book
    async with sec_db.begin() as db:
        if prior == "series_only":
            await db.execute(
                delete(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
            )
            (await db.get(Issue, iid)).store_date = DAY
        existing = Issue(
            series_id=sid,
            issue_number=19,
            issue_number_text="19",
            title="Existing",
            store_date=date(2026, 4, 8),
            status=IssueStatus.SKIPPED,
        )
        db.add(existing)
        await db.flush()
        existing_id = existing.id
    pages(reader)
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 200, result.text
    assert not result.json()["notices"]
    assert result.json()["locg_linked_count"] == (2 if prior == "series_only" else 1)
    assert reader.catalog.await_args_list == [call(178012, 0), call(178012, 2)]
    reader.issue_details.assert_not_awaited()
    async with sec_db() as db:
        claim = (
            await db.scalars(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == existing_id)
            )
        ).one()
        assert (claim.external_id, claim.verification_state) == ("19", "verified")
        assert claim.resource_url == "https://leagueofcomicgeeks.com/comic/19/batman-19"
        item = await db.get(Issue, existing_id)
        assert item.title == "Existing" and item.status == IssueStatus.SKIPPED
    pages(reader)
    repeated = await refresh(authenticated_client, sid)
    assert repeated.status_code == 200 and repeated.json()["locg_linked_count"] == 0


async def test_unconfirmed_catalog_cannot_seed_new_issues(book, authenticated_client, sec_db):
    from sqlalchemy import delete

    reader, sid, iid = book
    async with sec_db.begin() as db:
        await db.execute(delete(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid))
        (await db.get(Issue, iid)).store_date = date(2026, 3, 12)
    pages(reader)
    response = await refresh(authenticated_client, sid)
    assert response.status_code == 409 and "confirm a matching issue" in response.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 1 and not state.issues[0].identities
    reader.issue_details.assert_not_awaited()


async def test_refresh_separates_confirmed_conflicts_and_explicitly_unlinked_issues(
    book, authenticated_client, sec_db
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.services.metadata_identity_review import reject_verified_link

    reader, sid, _ = book
    async with sec_db.begin() as db:
        for n in (19, 20, 21, 22):
            member = Issue(
                series_id=sid,
                issue_number=n,
                issue_number_text=str(n),
                store_date=None if n == 20 else DAY,
            )
            db.add(member)
            await db.flush()
            if n == 21:
                db.add(
                    IssueExternalIdentity(
                        issue_id=member.id,
                        identity_namespace="locg",
                        external_id="21",
                        verification_state="verified",
                        evidence_kind="user_selection",
                    )
                )
                await db.flush()
                ref = ExternalIdentityRef(IdentityNamespace.LOCG, MetadataEntityKind.ISSUE, "21")
                await reject_verified_link(db, member.id, ref, 1, "a" * 64)
    reader.catalog.return_value = CatalogPage(
        series_id=178012,
        offset=0,
        total=6,
        items=tuple(
            Publication(
                id=1511525 if n == 18 else n,
                title=f"Absolute Batman #{n}",
                store_date=date(2026, 3, 12) if n == 22 else DAY,
            )
            for n in range(18, 24)
        ),
    )
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 200, result.text
    assert result.json()["locg_linked_count"] == 1
    notices = " ".join(result.json()["notices"])
    assert "#20" in notices and "#22" in notices and "#19" not in notices and "#21" not in notices
    async with sec_db() as db:
        claims = await db.scalars(select(IssueExternalIdentity.external_id))
        assert set(claims) == {"1511525", "19", "23"}
    reader.issue_details.assert_not_awaited()


async def test_preserve_locked_blanks_and_do_not_refresh_edition_choices(
    book, authenticated_client, sec_db
):
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    reader, sid, iid = book
    client = authenticated_client
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    original = (await client.get(url)).json()
    edited = await client.patch(
        url,
        json={
            "library_revision": original["revision"],
            "edits": {
                "page_count": {"source": "custom", "value": "32", "protect": True},
                "title": {"source": "clear", "protect": True},
                "store_date": {"source": "clear", "protect": True},
            },
        },
        headers=csrf(client),
    )
    assert edited.status_code == 200, edited.text
    reader.issue_details.return_value = IssueDetails(
        contents=detail(
            '<section id="stories">' + story(1, "Story", "Keres") + "</section>"
        ).contents,
        description="Summary",
        page_count=48,
        release_date="2026-03-11",
        edition_format="Digital",
        price="$2.99",
    )
    result = await refresh_issue(client, iid)
    assert result.status_code == 200, result.text
    pages(reader)
    assert (await refresh(client, sid)).status_code == 200
    async with sec_db() as db:
        item = (await read_series_refresh_state(db, sid, issue_ids=(iid,))).issues[0]
        assert item.values.page_count == 32 and item.values.store_date is None
        assert item.values.title is None
        assert item.values.description == "Summary" and item.values.edition_format is None
        assert not item.values.prices


async def test_changed_issue_link_rolls_back(book, authenticated_client, sec_db):
    reader, _, iid = book

    async def relink(*args):
        async with sec_db.begin() as db:
            link = await db.scalar(select(IssueExternalIdentity))
            link.revision += 1
        return IssueDetails(page_count=48)

    reader.issue_details.side_effect = relink
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "changed" in result.text, result.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count is None


@pytest.fixture
async def mixed(book, authenticated_client, sec_db):
    _, sid, iid = book
    enabled = await authenticated_client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(authenticated_client),
    )
    assert enabled.status_code == 200
    async with sec_db.begin() as db:
        attrs = dict(
            identity_namespace="metron",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="42", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="123", **attrs))
    return book


@pytest.mark.parametrize("series_sync", [True, False])
async def test_verified_edition_cascades_per_field_without_guessing_currency(
    mixed, authenticated_client, sec_db, sec_app, monkeypatch, series_sync
):
    from unittest.mock import AsyncMock

    from pullbox.providers.metadata.metron_normalization import issue_detail
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    reader, sid, iid = mixed
    client = authenticated_client
    await set_locg_priority(client)
    data = issue_detail(
        {
            "id": 123,
            "series": {"id": 42},
            "number": "18",
            "alt_number": "688",
            "upc": "75960621641300111",
            "price": "4.99",
            "price_currency": "USD",
        }
    )
    metron = AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=data))
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    reader.issue_details.return_value = IssueDetails(
        upc="759606216413-00111",
        price="$5.99",
        cover_type="Card stock",
        distributor_sku="ABC-123",
        edition_format="Comic",
        foc_date="2026-02-02",
    )
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    saved = (await client.get(url)).json()
    edited = await client.patch(
        url,
        headers=csrf(client),
        json={
            "library_revision": saved["revision"],
            "edits": {"distributor_sku": {"source": "clear", "protect": True}},
        },
    )
    assert edited.is_success, edited.text
    for _ in range(2):
        async with sec_db() as db:
            await refresh_issue_from_sources(
                db,
                iid,
                gcd_api_enabled=False,
                series_sync=series_sync,
                locg=sec_app.state.locg_discovery,
            )
            await db.commit()
        async with sec_db() as db:
            issue = (await read_series_refresh_state(db, sid)).issues[0]
        values = issue.values
        assert values.alternative_number == "688"
        assert values.foc_date == date(2026, 2, 2)
        assert values.upc == "759606216413-00111"
        assert values.gtin == "759606216413"
        assert values.prices[0].label() == "4.99 USD"
        assert values.cover_type == "Cardstock" and values.edition_format == "Comic"
        assert values.distributor_sku is None
        origins = {o.field: o for o in issue.baseline.origins}
        assert origins["upc"].copied_from == "locg"
        assert origins["cover_type"].copied_from == "locg"
        assert origins["prices"].managed_source == "metron_api"
        assert origins["distributor_sku"].user_override


@pytest.mark.parametrize(
    "metron_upc,locg_upc,duplicate",
    [
        ("75960621641300111", "75960621641300121", False),
        ("759606216413", "759606216413", False),
        ("75960621641300111", "75960621641300111", True),
    ],
)
async def test_conflicting_or_ambiguous_covers_do_not_block_description(
    mixed, authenticated_client, sec_db, monkeypatch, metron_upc, locg_upc, duplicate
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import (
        CatalogCover,
        EditionChoices,
        MetadataFetch,
        SourceStatus,
    )
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    data = issue_row(
        issue_number_text="18",
        issue_number_key="18",
        edition_choices=EditionChoices(upc=metron_upc, prices="5.99 USD"),
    )
    if duplicate:
        data.alternate_covers = (CatalogCover(category="other", name="B", barcode=metron_upc),)
    monkeypatch.setattr(
        MetadataSourceRegistry,
        "issue",
        AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=data)),
    )
    reader.issue_details.return_value = IssueDetails(
        upc=locg_upc,
        description="Verified summary",
        edition_format="Print",
    )
    result = await refresh_issue(authenticated_client, iid)
    assert result.is_success, result.text
    async with sec_db() as db:
        values = (await read_series_refresh_state(db, sid)).issues[0].values
    assert values.description == "Verified summary"
    assert not values.upc and not values.prices and not values.edition_format


@pytest.mark.parametrize("price,expected", [("$4.99", "4.99 USD"), ("$3.99", None)])
async def test_verified_cached_release_confirms_currency_not_a_different_amount(
    book, authenticated_client, sec_db, sec_app, price, expected
):
    from tests.api.test_locg_persistence import exact_release, insert_feed, storage

    reader, sid, iid = book
    client = authenticated_client
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=storage(sec_db))
    await insert_feed(sec_db, exact_release())
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    upc = "75960621641300111"
    edited = await client.patch(
        url,
        headers=csrf(client),
        json={
            "library_revision": (await client.get(url)).json()["revision"],
            "edits": {"upc": {"source": "custom", "value": upc, "protect": True}},
        },
    )
    assert edited.is_success, edited.text
    reader.issue_details.return_value = IssueDetails(upc=upc, price=price)
    result = await refresh_issue(client, iid)
    assert result.is_success, result.text
    async with sec_db() as db:
        values = (await read_series_refresh_state(db, sid)).issues[0].values
    assert (values.prices[0].label() if values.prices else None) == expected
    assert values.community_rating == "4.4"
    reader.issue_details.assert_awaited_once()


async def test_saved_isbn_confirms_only_the_same_edition(book, authenticated_client, sec_db):
    reader, sid, iid = book
    client = authenticated_client
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    edited = await client.patch(
        url,
        headers=csrf(client),
        json={
            "library_revision": (await client.get(url)).json()["revision"],
            "edits": {"isbn": {"source": "custom", "value": "0-306-40615-2", "protect": True}},
        },
    )
    assert edited.is_success, edited.text
    for code, expected in (("9783161484100", None), ("9780306406157", "Hardcover")):
        reader.issue_details.return_value = IssueDetails(isbn=code, edition_format="Hardcover")
        response = await refresh_issue(client, iid)
        assert response.is_success, response.text
        async with sec_db() as db:
            values = (await read_series_refresh_state(db, sid)).issues[0].values
        assert values.isbn == "0-306-40615-2" and values.edition_format == expected


async def test_restored_locg_link_does_not_call_existing_metron_or_report_its_outage(
    mixed, sec_db, sec_app, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    reader, sid, _ = mixed
    offline = AsyncMock(return_value=MetadataFetch(status=SourceStatus.TIMEOUT))
    for name in ("series", "issues", "issue"):
        monkeypatch.setattr(MetadataSourceRegistry, name, offline)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=True, before=None)
        entry = await sync._row(db, sid)
        entry.payload = {**entry.payload, "scope": ["locg"]}
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    await queue.step(sid)
    await queue.step(sid)
    offline.assert_not_awaited()
    reader.catalog.assert_awaited_once()
    reader.issue_details.assert_awaited_once()
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert progress.phase == "files" and not progress.failures and not progress.notices


async def set_locg_priority(client, *, prefer_core=True):
    sources = (await client.get("/api/v1/metadata/sources")).json()
    others = [item["source"] for item in sources]
    result = await client.put(
        "/api/v1/metadata/priorities",
        headers=csrf(client),
        json={
            "order": ["locg", *others],
            "domain_orders": {} if prefer_core else {"core": [*others, "locg"]},
            "revisions": {item["source"]: item["revision"] for item in sources},
        },
    )
    assert result.status_code == 200, result.text


async def test_scoped_locg_link_cascades_into_unlocked_edits_not_protected_or_ranked_values(
    mixed, authenticated_client, sec_db, sec_app, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    client = authenticated_client
    data = issue_row(issue_number_text="18", issue_number_key="18", page_count=36)
    metron = AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=data))
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db, iid, gcd_api_enabled=False, only_sources=frozenset({"metron_api"})
        )
        await db.commit()
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    saved = (await client.get(url)).json()
    edited = await client.patch(
        url,
        json={
            "library_revision": saved["revision"],
            "edits": {
                "description": {"source": "custom", "value": "Unlocked draft", "protect": False},
                "store_date": {"source": "clear", "protect": True},
            },
        },
        headers=csrf(client),
    )
    assert edited.is_success, edited.text
    reader.issue_details.return_value = IssueDetails(
        description="LOCG summary",
        characters=("Bruce Wayne",),
        page_count=28,
        release_date="2026-03-11",
        price="$4.99",
    )
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db,
            iid,
            gcd_api_enabled=False,
            series_sync=True,
            scoped_link=True,
            locg=sec_app.state.locg_discovery,
            only_sources=frozenset({"locg"}),
        )
        await db.commit()
    metron.assert_awaited_once()
    reader.issue_details.assert_awaited_once()
    async with sec_db() as db:
        item = (await read_series_refresh_state(db, sid)).issues[0]
    values = item.values
    assert values.description == "LOCG summary"
    assert values.characters == ("Bruce Wayne",)
    assert values.page_count == 36 and values.store_date is None
    assert values.title == "Keep me" and not values.prices
    origins = {o.field: o for o in item.baseline.origins}
    assert origins["description"].copied_from == "locg"
    assert origins["characters"].copied_from == "locg"
    assert origins["page_count"].source == "metron_api"
    assert origins["store_date"].user_override


async def test_locg_priority_protects_saved_details_and_respects_core_override(
    mixed, authenticated_client, sec_db, monkeypatch
):
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    client = authenticated_client
    data = issue_row(
        issue_number_text="18",
        issue_number_key="18",
        page_count=36,
        description="Metron summary",
        list_choices={"characters": ("Bruce Wayne",)},
    )

    async def metron(self, source, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=data)

    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    reader.issue_details.return_value = IssueDetails(
        page_count=28, description="LOCG summary", characters=("Batman",)
    )

    async def check(pages, summary, characters, source):
        result = await refresh_issue(client, iid)
        assert result.status_code == 200, result.text
        async with sec_db() as db:
            saved = (await read_series_refresh_state(db, sid)).issues[0]
            assert saved.values.page_count == pages
            assert saved.values.description == summary
            assert saved.values.characters == characters
            for field in ("description", "page_count", "characters"):
                origin = next(o for o in saved.baseline.origins if o.field == field)
                assert not origin.user_override
                assert (origin.copied_from or origin.source) == source

    await check(36, "Metron summary", ("Bruce Wayne",), "metron_api")
    await set_locg_priority(client)
    await check(28, "LOCG summary", ("Batman",), "locg")
    reader.issue_details.side_effect = LocgPausedError(600)
    await check(28, "LOCG summary", ("Batman",), "locg")
    await set_locg_priority(client, prefer_core=False)
    await check(36, "Metron summary", ("Bruce Wayne",), "metron_api")


async def test_unlocked_editor_selection_survives_lower_priority_refresh(
    mixed, authenticated_client, monkeypatch
):
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, _, iid = mixed
    client = authenticated_client
    data = issue_row(
        issue_number_text="18",
        issue_number_key="18",
        page_count=36,
        description="Metron summary",
        list_choices={"characters": ("Bruce Wayne",)},
    )

    async def metron(self, source, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=data)

    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    editor = f"/api/v1/issues/{iid}/metadata-editor"
    assert (await refresh_issue(client, iid)).status_code == 200
    rows = (await client.get(editor + "/sources")).json()["sources"]
    row = next(r for r in rows if r["source"] == "locg")
    saved = (await client.get(editor + "/library")).json()
    assert saved["values"]["page_count"] == "36"
    response = await client.patch(
        editor + "/library",
        headers=csrf(client),
        json={
            "library_revision": saved["revision"],
            "edits": {
                "page_count": {
                    "source": "custom",
                    "value": row["values"]["page_count"],
                    "protect": False,
                    "selection": {"source": "locg", "proof": row["proofs"]["page_count"]},
                },
                "description": {"source": "custom", "value": "My summary", "protect": True},
                "characters": {"source": "clear", "protect": True},
            },
        },
    )
    assert response.status_code == 200, response.text
    await set_locg_priority(client)
    reader.issue_details.return_value = IssueDetails(
        description="LOCG summary", characters=("Batman",)
    )
    for enabled in (True, False):
        monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", enabled)
        result = await refresh_issue(client, iid)
        assert result.status_code == 200, result.text
        saved = (await client.get(editor + "/library")).json()
        assert saved["values"]["page_count"] == ("28" if enabled else "36")
        assert "page_count" not in saved["protected_fields"]
        assert saved["values"]["description"] == "My summary"
        assert not saved["values"].get("characters")


@pytest.mark.parametrize("blocked", ["metron", "locg", "timeout", "changed_link", "renumbered"])
async def test_series_checkpoints_only_waiting_sources_and_revalidates_on_restart(
    mixed, sec_app, sec_db, monkeypatch, blocked
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    page = issue_row(issue_number_text="18", issue_number_key="18", page_count=36)
    metron = AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=page))
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    reader.issue_details.return_value = IssueDetails(page_count=28, description="Available")
    if blocked == "locg":
        reader.issue_details.side_effect = LocgPausedError(600)
    else:
        status = SourceStatus.TIMEOUT if blocked == "timeout" else SourceStatus.RATE_LIMITED
        metron.side_effect = [
            MetadataFetch(status=status, retry_after_seconds=600),
            metron.return_value,
        ]
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0

    def worker():
        return sync.SeriesSyncQueue(sec_db, AsyncMock(), artwork, sec_app.state.locg_discovery)

    async with sec_db.begin() as db:
        if blocked == "renumbered":
            await db.execute(update(Issue).where(Issue.id == iid).values(issue_number_text=None))
        await sync.enqueue(db, sid, "operator", linked=False, before=None)
    await worker().step(sid)
    async with sec_db.begin() as db:
        saved = (await db.get(Issue, iid)).page_count
        assert saved == (36 if blocked == "locg" else 28)
        progress = await sync.status(db, sid)
        assert progress.waiting and progress.done == 0 and not progress.review
        if blocked == "renumbered":
            await db.execute(update(Issue).where(Issue.id == iid).values(issue_number=19))
        if blocked == "changed_link":
            await db.execute(
                update(IssueExternalIdentity)
                .where(
                    IssueExternalIdentity.issue_id == iid,
                    IssueExternalIdentity.identity_namespace == "metron",
                )
                .values(revision=IssueExternalIdentity.revision + 1)
            )
    restarted = worker()
    await restarted.step(sid)
    artwork.queue_added.assert_not_awaited()
    metron.assert_awaited_once()
    reader.issue_details.assert_awaited_once()
    reader.issue_details.side_effect = None

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(UTC) + timedelta(minutes=11)

    monkeypatch.setattr(sync, "datetime", Later)
    await restarted.step(sid)
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert progress.phase == "files" and progress.done == 1 and not progress.waiting
        if blocked in {"changed_link", "renumbered"}:
            assert progress.failures[0].code == "changed_link"
            assert progress.failures[0].number == "18"
            metron.assert_awaited_once()
            return
        assert (await db.get(Issue, iid)).page_count == 36
        assert not progress.failures
    assert metron.await_count == (1 if blocked == "locg" else 2)
    assert reader.issue_details.await_count == (2 if blocked == "locg" else 1)


async def test_series_sync_keeps_metron_and_caches_locg_alternatives(
    mixed, authenticated_client, sec_app, sec_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    data = issue_row(
        issue_number_text="18",
        issue_number_key="18",
        page_count=32,
        store_date=DAY,
        description="Primary",
        list_choices={"characters": ("Bruce Wayne",)},
        universe_choices=(IssueUniverseEntry(name="Absolute Universe"),),
        credits=(MetadataCredit(name="Primary writer", role="Writer"),),
    )
    monkeypatch.setattr(
        MetadataSourceRegistry,
        "issue",
        AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=data)),
    )
    reader.issue_details.return_value = IssueDetails(
        characters=("Batman",),
        price="$4.99",
        page_count=48,
        description="Alternative",
        universes=(IssueUniverseEntry(name="Earth-0"),),
    )
    async with sec_db() as db:
        await refresh_issue_from_sources(
            db, iid, gcd_api_enabled=False, locg=sec_app.state.locg_discovery, series_sync=True
        )
        await db.commit()
    async with sec_db() as db:
        saved = (await read_series_refresh_state(db, sid)).issues[0]
        assert saved.values.page_count == 32 and saved.values.description == "Primary"
        assert saved.values.characters == ("Bruce Wayne",)
        assert saved.values.universes == data.universe_choices
        assert saved.values.credits[0].name == "Primary writer"
        assert not saved.values.prices
    url = f"/api/v1/issues/{iid}/metadata-editor/sources"
    sources = (await authenticated_client.get(url)).json()["sources"]
    row = next(item for item in sources if item["source"] == "locg")
    assert row["values"]["characters"] == "Batman"
    assert row["field_labels"]["universes"] == "LOCG (character cards)"
    assert row["price_options"]["display"] == "$4.99"
    reader.issue_details.assert_awaited_once()


async def test_no_eligible_locg_detail_cannot_hide_another_providers_failure(
    mixed, authenticated_client, sec_db, monkeypatch
):
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    reader, _, iid = mixed
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.description, issue.page_count, issue.store_date = "Existing", 32, DAY

    async def offline(self, source, external_id):
        return MetadataFetch(status=SourceStatus.TIMEOUT)

    monkeypatch.setattr(MetadataSourceRegistry, "issue", offline)
    await protect_relationships(authenticated_client, iid)
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "Metron" in result.text
    assert not reader.mock_calls


@pytest.mark.parametrize("paused,prefer_locg", [(True, False), (False, False), (False, True)])
async def test_linked_series_refresh_uses_priority_and_keeps_working_when_locg_paused(
    mixed, authenticated_client, sec_db, monkeypatch, paused, prefer_locg
):
    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    client = authenticated_client

    data = issue_row(issue_number_text="18", issue_number_key="18", page_count=36)

    async def metron(self, source, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def catalog(self, source, external_id, *, page=1):
        return MetadataFetch(status=SourceStatus.OK, data=MetadataPage(results=[data], total=1))

    async def profile(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=row(source).model_copy(update={"publisher": "Metron publisher", "issue_count": 1}),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    if prefer_locg:
        await set_locg_priority(client)
    if paused:
        reader.catalog.side_effect = LocgPausedError(200)
    elif not prefer_locg:
        # The multi-page fixture lacks a verified slug for issue 18.
        pages(reader)
    result = await refresh(client, sid)
    assert result.status_code == 200, result.text
    assert ("paused" in str(result.json()["notices"])) == paused
    reader.issue_details.assert_not_awaited()
    result = await refresh_issue(client, iid)
    assert result.status_code == 200, result.text
    assert ("paused" in str(result.json()["notices"])) == paused
    assert reader.issue_details.await_count == int(prefer_locg)
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid, issue_ids=(iid,))
        assert state.series.values.publisher == ("DC Comics" if prefer_locg else "Metron publisher")
        assert state.issues[0].values.page_count == (28 if prefer_locg else 36)
        assert (state.issues[0].values.store_date == DAY) == (not paused)


async def test_locg_catalog_store_date_follows_core_priority_even_without_detail_date(
    mixed, authenticated_client, sec_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    client = authenticated_client
    metron_date = date(2026, 3, 12)
    data = issue_row(
        issue_number_text="18",
        issue_number_key="18",
        store_date=metron_date,
        page_count=36,
        description="Metron issue",
    )
    profile = row(data.source).model_copy(
        update={"publisher": "Metron publisher", "description": "Metron summary", "issue_count": 1}
    )
    for method, result in (("series", profile), ("issues", MetadataPage(results=[data], total=1))):
        monkeypatch.setattr(
            MetadataSourceRegistry,
            method,
            AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=result)),
        )
    reader.catalog.return_value = CatalogPage(
        series_id=178012,
        offset=0,
        total=1,
        items=(Publication(id=1511525, title="Absolute Batman #18", store_date=DAY),),
    )
    for prefer_locg in (False, True, False):
        await set_locg_priority(client, prefer_core=prefer_locg)
        result = await refresh(client, sid)
        assert result.is_success, result.text
        async with sec_db() as db:
            state = await read_series_refresh_state(db, sid, issue_ids=(iid,))
        assert state.series.values.publisher == ("DC Comics" if prefer_locg else "Metron publisher")
        assert state.series.values.description == "Metron summary"
        issue = state.issues[0]
        assert issue.values.description == "Metron issue" and issue.values.page_count == 36
        assert issue.values.store_date == (DAY if prefer_locg else metron_date)
        origin = next(o for o in issue.baseline.origins if o.field == "store_date")
        assert (origin.copied_from or origin.source) == ("locg" if prefer_locg else "metron_api")
    reader.issue_details.assert_not_awaited()


@pytest.mark.parametrize("store_date", [None, date(2099, 1, 1)])
async def test_disable_during_locg_wait_finishes_without_false_review(
    book, sec_app, sec_db, monkeypatch, store_date
):
    from unittest.mock import AsyncMock

    from pullbox.core import metadata_proxy
    from pullbox.services import series_provider_sync as sync

    reader, sid, iid = book
    reader.issue_details.side_effect = LocgPausedError(600)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), artwork, sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).store_date = store_date
        await sync.enqueue(db, sid, "test", linked=False, before=None)
    await queue.step(sid)
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert progress.waiting and progress.done == 0 and not progress.locg_unreleased
    reader.issue_details.assert_awaited_once()
    reader.reset_mock()
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", False)
    await queue.step(sid)
    await queue.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.phase == "finished" and not state.review and not state.waiting
        assert any("LOCG is disabled" in message for message in state.notices)
    assert not reader.mock_calls


async def test_disabled_locg_does_not_block_queued_metron_updates(
    mixed, sec_app, sec_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None)
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
    metron = AsyncMock(
        return_value=MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(issue_number_text="18", issue_number_key="18", page_count=36),
        )
    )
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    await queue.step(sid)
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count == 36
        assert not (await sync.status(db, sid)).review
    assert not reader.mock_calls


async def test_background_refresh_commits_before_provider_io_and_rejects_duplicate(
    book, authenticated_client, sec_app, sec_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.models import JobState, UtilityJob

    reader, sid, _ = book
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
    client = authenticated_client
    url = f"/api/v1/series/{sid}/refresh"
    headers = {**csrf(client), "X-Pullbox-Series-Sync": "background"}
    reader.reset_mock()
    response = await client.post(url, headers=headers)
    assert response.status_code == 202, response.text
    assert response.headers["X-Pullbox-Series-Sync"] == "queued"
    run = response.json()
    assert run["phase"] == "catalog"
    async with sec_db() as db:
        assert (await db.get(UtilityJob, run["run_id"])).state == JobState.QUEUED
    assert (await client.post(url, headers=headers)).status_code == 409
    assert not reader.mock_calls
    await queue.step(sid)
    reader.catalog.assert_awaited_once()
    async with sec_db() as db:
        assert (await sync.status(db, sid)).phase == "issues"


async def test_interactive_series_refresh_captures_verified_relationships_and_queues_covers(
    book, authenticated_client, sec_app, sec_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
    from pullbox.services.series_provider_sync import SeriesSyncQueue

    reader, sid, iid = book
    reader.issue_details.return_value = IssueDetails(
        characters=("Bruce Wayne",),
        universes=(IssueUniverseEntry(name="Absolute Universe"),),
        credits=(MetadataCredit(name="Test Creator", role="Writer"),),
    )
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = SeriesSyncQueue(sec_db, AsyncMock(), artwork, sec_app.state.locg_discovery)
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 200, result.text
    assert result.headers["X-Pullbox-Series-Sync"] == "queued"
    reader.issue_details.assert_not_awaited()
    await queue.step(sid)
    await queue.step(sid)
    artwork.queue_added.assert_awaited_once_with(sid)
    async with sec_db() as db:
        item = (await read_series_refresh_state(db, sid)).issues[0]
        assert item.local_id == iid and item.values.characters == ("Bruce Wayne",)
        assert not item.values.universes
        assert item.values.credits[0].name == "Test Creator"
        origins = {o.field: o.copied_from for o in item.baseline.origins}
        assert all(origins[key] == "locg" for key in ("credits", "characters"))
        assert "universes" not in origins


@pytest.fixture
async def series_run(book, authenticated_client, sec_app, sec_db, monkeypatch):
    from unittest.mock import AsyncMock

    from pullbox.services.series_provider_sync import SeriesSyncQueue, status

    _, sid, _ = book
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = SeriesSyncQueue(sec_db, AsyncMock(), artwork, sec_app.state.locg_discovery)
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)

    async def run():
        result = await refresh(authenticated_client, sid)
        assert result.status_code == 200, result.text
        assert result.headers["X-Pullbox-Series-Sync"] == "queued"
        await queue.step(sid)
        await queue.step(sid)
        artwork.queue_added.assert_awaited_once_with(sid)
        async with sec_db() as db:
            progress = await status(db, sid)
            assert progress.phase == "finished" and progress.done == progress.total == 1
            return progress

    return run


async def test_parser_diagnostics_identify_sync_without_retaining_html(
    book, series_run, monkeypatch
):
    import structlog

    from pullbox.providers.metadata import locg_reader

    pytest.importorskip("selectolax.parser")
    reader, sid, iid = book
    monkeypatch.setattr(
        locg_reader, "logger", structlog.wrap_logger(None, cache_logger_on_first_use=False)
    )
    markup = (
        b'<link rel="canonical" href="/comic/1511525/absolute-batman-18">'
        b'<div class="series-meta"><a href="/comics/series/178012/book">Book</a></div>'
        b"<h1>Absolute Batman #18</h1><h1>private-content #19</h1>"
    )
    reader.issue_details.side_effect = lambda parent, row: locg_reader._parse_detail(
        markup, parent, row
    )
    with structlog.testing.capture_logs(
        processors=[structlog.contextvars.merge_contextvars]
    ) as logs:
        progress = await series_run()
    entry = next(item for item in logs if item["event"] == "locg_issue_detail_rejected")
    assert (entry["run_id"], entry["series_id"], entry["issue_id"]) == (progress.run_id, sid, iid)
    assert entry["reason"] == "conflicting_heading" and entry["conflicting_headings"] == 1
    assert "private-content" not in str(entry) and "/comic/" not in str(entry)
    assert "run_id" not in structlog.contextvars.get_contextvars()


async def test_series_sync_queue_and_activity_control_the_same_checkpoint(
    book, sec_db, sec_app, authenticated_client, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.job_queue import JobQueueManager
    from pullbox.utilities.job_queue_dispatch_start import load_next_dispatch_candidate
    from pullbox.utilities.models import UtilityJob

    reader, sid, _ = book
    manager = JobQueueManager(sec_db)
    queue = sync.SeriesSyncQueue(sec_db, manager, AsyncMock(), sec_app.state.locg_discovery)
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
    client = authenticated_client
    url = f"/api/v1/series/{sid}/metadata-sync"
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "local", linked=True, before=None)
    state = (await client.get(url)).json()
    job_id = state["run_id"]
    endpoint = "/api/v1/utilities/jobs/" + job_id
    jobs = (await client.get("/api/v1/utilities/jobs")).json()["jobs"]
    job = next(j for j in jobs if j["id"] == job_id)
    assert job["job_type"] == "series_metadata_sync"
    assert job["total_items"] == 1
    assert job["series_id"] == sid
    assert "catalog" in job["status_message"].lower()
    assert (await client.get("/utilities?tab=queue")).text.count(job_id) >= 1

    async def activity():
        items = (await client.get("/api/v1/activity")).json()["operations"]
        return next(item for item in items if item["operation_key"] == job_id)

    initial = await activity()
    assert initial["detail_url"] == f"/series/{sid}"
    assert initial["source_label"] == "Metadata synchronization"
    assert initial["title"] == "Absolute Batman"
    assert initial["detail_snapshot"]["resume_at"] is None
    async with sec_db.begin() as db:
        assert await load_next_dispatch_candidate(db) is None
        await manager.recover_interrupted_jobs(db)
    assert (await client.post(endpoint + "/pause", headers=csrf(client))).is_success
    assert (await client.get(url)).json()["paused"]
    assert (await activity())["state"] == "paused"
    await queue.step(sid)
    reader.catalog.assert_not_awaited()
    queue.changed.clear()
    assert (await client.post(endpoint + "/resume", headers=csrf(client))).is_success
    assert queue.changed.is_set()
    assert not (await client.get(url)).json()["paused"]
    assert (await client.post(endpoint + "/cancel?rollback=true", headers=csrf(client))).is_error
    assert (await client.post(endpoint + "/cancel", headers=csrf(client))).is_success
    assert (await client.get(url)).json()["phase"] == "cancelled"
    assert (await activity())["state"] == "cancelled"
    assert job_id in (await client.get("/utilities?tab=history")).text
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "local", linked=False, before=None)
        assert (await db.get(UtilityJob, job_id)).state == "CANCELLED"
    assert (await client.post(endpoint + "/cancel", headers=csrf(client))).is_error
    assert (await client.get(url)).json()["phase"] == "issues"


async def test_activity_shows_the_provider_checkpoint_not_a_manual_resume_time(
    book, sec_db, sec_app, authenticated_client, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.job_queue import JobQueueManager

    _, sid, _ = book
    queue = sync.SeriesSyncQueue(
        sec_db, JobQueueManager(sec_db), AsyncMock(), sec_app.state.locg_discovery
    )
    monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
    client = authenticated_client
    async with sec_db.begin() as db:
        run = await sync.enqueue(db, sid, "local", linked=False, before=None)

    async def activity():
        items = (await client.get("/api/v1/activity")).json()["operations"]
        return next(item for item in items if item["operation_key"] == run.run_id)

    monkeypatch.setattr(
        queue, "_issue", AsyncMock(side_effect=sync.ProviderWaitError(600, "ComicVine API"))
    )
    before = datetime.now(UTC)
    await queue.step(sid)
    wait = await activity()
    assert wait["state"] == "running"
    assert wait["message"] == "Waiting for Comic Vine API"
    resume = wait["detail_snapshot"]["resume_at"]
    assert before <= datetime.fromisoformat(resume) - timedelta(seconds=600) <= datetime.now(UTC)
    endpoint = "/api/v1/utilities/jobs/" + run.run_id
    for action in ("pause", "resume", "cancel"):
        assert (await client.post(endpoint + "/" + action, headers=csrf(client))).is_success
        current = await activity()
        assert current["detail_snapshot"]["resume_at"] == (resume if action == "resume" else None)


async def test_catalog_cooldown_retries_only_waiting_provider(mixed, sec_db, sec_app, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    data = issue_row(issue_number_text="18", issue_number_key="18")

    async def profile(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK, data=row(source).model_copy(update={"issue_count": 1})
        )

    catalog = AsyncMock(
        return_value=MetadataFetch(
            status=SourceStatus.OK, data=MetadataPage(results=[data], total=1)
        )
    )
    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    reader.catalog.side_effect = [
        LocgPausedError(120),
        CatalogPage(
            series_id=178012,
            offset=0,
            total=1,
            items=(Publication(id=1511525, title="Absolute Batman #18", store_date=DAY),),
        ),
    ]
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None, include_catalog=True)
    await queue.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.catalog_updated and state.waiting and not state.notices
    catalog.assert_awaited_once()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(UTC) + timedelta(minutes=3)

    monkeypatch.setattr(sync, "datetime", Later)
    await queue.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.phase == "issues" and not state.notices
        assert (await db.get(Issue, iid)).store_date == DAY
    catalog.assert_awaited_once()
    assert reader.catalog.await_count == 2


async def test_locg_catalog_cooldown_is_not_a_failed_refresh(book, sec_db, sec_app):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    reader, sid, _ = book
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    reader.catalog.side_effect = LocgPausedError(120, hourly=True)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None, include_catalog=True)
    await queue.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.phase == "catalog" and state.waiting and not state.paused
        assert state.wait_reason == "LOCG hourly request limit" and not state.notices
    await queue.step(sid)
    reader.catalog.assert_awaited_once()


@pytest.mark.parametrize("wait_type", ["spacing", "hourly", "429", "provider"])
async def test_repeated_cooldown_never_pauses_or_warns(
    book, sec_db, sec_app, monkeypatch, wait_type
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.models import UtilityJob

    class Later(datetime):
        now_at = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at

    monkeypatch.setattr(sync, "datetime", Later)
    reader, sid, _ = book
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        run = await sync.enqueue(db, sid, "local", linked=False, before=None)
    if wait_type == "provider":
        monkeypatch.setattr(
            queue, "_issue", AsyncMock(side_effect=sync.ProviderWaitError(30, "GCD API"))
        )
    else:
        reader.issue_details.side_effect = LocgPausedError(
            30, hourly=wait_type == "hourly", status=429 if wait_type == "429" else None
        )
    for _ in range(5):
        await queue.step(sid)
        async with sec_db() as db:
            work = sync._Work.model_validate((await sync._row(db, sid)).payload)
            assert not work.progress.paused and not work.progress.notices
            assert work.progress.waiting and work.due == Later.now_at + timedelta(seconds=30)
            assert not work.waits and all(not item.attempts for item in work.deferred)
            assert (await db.get(UtilityJob, run.run_id)).warning_count == 0
        Later.now_at += timedelta(seconds=31)
    if wait_type != "provider":
        reader.issue_details.side_effect = None
        reader.issue_details.return_value = IssueDetails(page_count=28)
        await queue.step(sid)
        async with sec_db() as db:
            state = await sync.status(db, sid)
            assert state.done == 1 and not state.waiting and not state.review


async def test_series_defers_temporary_locg_unavailability(book, sec_db, sec_app):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    reader, sid, _ = book
    reader.issue_details.side_effect = OSError("temporary provider outage")
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "local", linked=False, before=None)
    await queue.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.waiting and state.wait_reason == "LOCG temporary outage"
        assert not state.failures and not state.notices


async def test_legacy_cooldown_warning_is_removed_without_auto_resuming(book, sec_db):
    from pullbox.services import series_provider_sync as sync

    _, sid, _ = book
    async with sec_db.begin() as db:
        run = await sync.enqueue(db, sid, "local", linked=False, before=None)
        await sync.control(db, sid, run.run_id, "pause")
        row = await sync._row(db, sid)
        notice = "Provider still unavailable. Check Metadata settings before resuming."
        row.payload = {
            **row.payload,
            "progress": {
                **row.payload["progress"],
                "wait_reason": "LOCG request cooldown",
                "notices": [notice, "Review an unverified match."],
            },
        }
    async with sec_db.begin() as db:
        status = await sync.status(db, sid)
        assert status.paused and status.notices == ["Review an unverified match."]
        result = await sync.control(db, sid, run.run_id, "resume")
        assert not result.paused and not result.wait_reason
        assert result.notices == ["Review an unverified match."]


async def test_series_sync_retry_only_failed_details(
    book, series_run, authenticated_client, sec_app, sec_db, monkeypatch
):
    import structlog
    from structlog.testing import capture_logs

    from pullbox.services import series_provider_sync

    monkeypatch.setattr(
        series_provider_sync, "logger", structlog.wrap_logger(None, cache_logger_on_first_use=False)
    )
    reader, sid, iid = book
    reader.issue_details.side_effect = TimeoutError("private-proxy-address")
    with capture_logs() as events:
        progress = await series_run()
    assert progress.review == 1 and progress.can_retry
    (failure,) = progress.failures
    assert failure.number == "18" and failure.provider == "LOCG"
    assert failure.code == "timeout" and "timed out" in failure.message
    assert "private-proxy-address" not in progress.model_dump_json() + str(events)
    log = next(item for item in events if item["event"] == "series_lookup_failed")
    assert (log["series_id"], log["issue_id"], log["run_id"]) == (sid, iid, progress.run_id)
    assert log["reason"] == "timeout" and log["rate_wait_ms"] == 0
    assert log["elapsed_ms"] >= 0
    reader.reset_mock()
    reader.issue_details.side_effect = None
    url = f"/api/v1/series/{sid}/metadata-sync"
    body = {"run_id": progress.run_id, "action": "retry"}
    client = authenticated_client
    panel = await client.get(f"/htmx/utilities/jobs/{progress.run_id}/detail")
    assert "Retry failed lookups" in panel.text and progress.run_id in panel.text
    response = await client.post(url, json=body, headers=csrf(client))
    assert response.status_code == 200 and response.json()["retrying"]
    assert response.json()["run_id"] != progress.run_id
    assert (await client.post(url, json=body, headers=csrf(client))).status_code == 409
    queue = sec_app.state.series_sync
    await queue.step(sid)
    result = (await client.get(url)).json()
    assert result["phase"] == "finished" and result["done"] == result["total"] == 1
    assert not result["failures"] and not result["can_retry"] and not result["review"]
    jobs = (await client.get("/api/v1/utilities/jobs")).json()["jobs"]
    first = next(j for j in jobs if j["id"] == progress.run_id)
    second = next(j for j in jobs if j["id"] == result["run_id"])
    assert first["state"] == second["state"] == "COMPLETED"
    assert first["warning_count"] and not second["warning_count"]
    assert first["failed_items"] == 1 and first["completed_items"] == 0
    assert first["progress_pct"] == 100
    original = await client.get(f"/api/v1/utilities/jobs/{progress.run_id}/logs")
    assert "private-proxy-address" not in original.text
    exceptions = [row for row in original.json()["entries"] if row["level"] in {"WARNING", "ERROR"}]
    assert len(exceptions) == 1
    detail = exceptions[0]["extra"]["details"]
    assert (detail["issue_id"], detail["provider"], detail["error_code"]) == (
        iid,
        "LOCG",
        "timeout",
    )
    assert detail["retryable"] and detail["external_id"]
    assert "#18" in exceptions[0]["message"] and "timed out" in exceptions[0]["message"]
    retry = await client.get(f"/api/v1/utilities/jobs/{result['run_id']}/logs")
    assert progress.run_id in retry.text
    assert not any(row["level"] != "INFO" for row in retry.json()["entries"])
    panel = await client.get(f"/htmx/utilities/jobs/{progress.run_id}/detail")
    assert "timed out" in panel.text and f'href="/issues/{iid}"' in panel.text
    assert "Retry failed lookups" not in panel.text
    assert second["completed_items"] == 1
    reader.issue_details.assert_awaited_once()
    reader.catalog.assert_not_awaited()
    queue.artwork.queue_added.assert_awaited_once()
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count == 28


@pytest.mark.parametrize("timeout", [False, True])
async def test_series_sync_rate_spacing_is_not_request_time(
    book, series_run, sec_db, monkeypatch, authenticated_client, timeout
):
    import asyncio
    from datetime import UTC, datetime, timedelta

    from pullbox.services import locg_budget
    from pullbox.services.locg_cache import LocgStore

    now = datetime.now(UTC)
    store = LocgStore(sec_db, now=lambda: now)
    reader, sid, _ = book
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def hold_spacing(delay):
        nonlocal now
        waiting.set()
        await release.wait()
        now += timedelta(seconds=delay)

    monkeypatch.setattr(locg_budget, "wait_for_spacing", hold_spacing)

    async def slow_slot(*args):
        interval = await store.finish(await store.reserve("Catalog"), 200)
        budget, _ = locg_budget._detail.get()
        deadline = budget.when()
        started = await store.reserve("Issue details")
        try:
            # Check the exact allowance without racing SQLite against a short wall clock.
            assert budget.when() == deadline + interval
            if timeout:
                # Expire the real timeout only at the simulated provider I/O boundary.
                budget.reschedule(asyncio.get_running_loop().time())
                await asyncio.sleep(0)
        finally:
            await store.finish(started, None if timeout else 200)
        return IssueDetails(page_count=32)

    reader.issue_details.side_effect = slow_slot
    task = asyncio.create_task(series_run())
    url = f"/api/v1/series/{sid}/metadata-sync"
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        state = (await authenticated_client.get(url)).json()
        assert state["waiting"] and "spacing" in state["wait_reason"]
        assert not state["failures"]
        items = (await authenticated_client.get("/api/v1/activity")).json()["operations"]
        item = next(op for op in items if op["operation_key"] == state["run_id"])
        assert item["message"] == "Waiting for LOCG request spacing"
        assert item["detail_snapshot"]["resume_at"]
    finally:
        release.set()
        progress = await task
    assert not progress.waiting and progress.wait_reason is None
    items = (await authenticated_client.get("/api/v1/activity")).json()["operations"]
    completed = next(op for op in items if op["operation_key"] == progress.run_id)
    assert not completed["detail_snapshot"]["resume_at"]
    if timeout:
        assert progress.can_retry and progress.failures[0].code == "timeout"
    else:
        assert not progress.review and not progress.failures
    assert (await store.diagnostics()).total == 2


@pytest.mark.parametrize("changed", [False, True])
async def test_series_sync_legacy_missing_details_are_bound_to_the_verified_issue(
    book, series_run, sec_db, sec_app, changed
):
    from pullbox.services import series_provider_sync as sync

    reader, sid, iid = book
    async with sec_db.begin() as db:
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.issue_id == iid)
            .values(resource_url="https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18")
        )
    reader.issue_details.side_effect = TimeoutError()
    progress = await series_run()
    async with sec_db.begin() as db:
        row = await sync._row(db, sid)
        previous = dict(row.payload)
        previous.pop("targets", None)
        summary = dict(previous["progress"])
        summary.pop("failures", None)
        summary.pop("can_retry", None)
        summary.update(locg_unreleased=1, locg_examples=["27"])
        row.payload = {**previous, "progress": summary}
    async with sec_db.begin() as db:
        state = await sync.status(db, sid)
        assert state.can_retry and [item.code for item in state.failures] == ["legacy"]
        assert not db.dirty
        state = await sync.control(db, sid, progress.run_id, "retry")
        assert state.total == 1 and state.locg_examples == ["27"]
    if changed:
        async with sec_db.begin() as db:
            await db.execute(
                update(IssueExternalIdentity)
                .where(IssueExternalIdentity.issue_id == iid)
                .values(revision=2)
            )
    reader.reset_mock()
    reader.issue_details.side_effect = None
    await sec_app.state.series_sync.step(sid)
    async with sec_db() as db:
        state = await sync.status(db, sid)
        assert state.phase == "finished" and not state.can_retry
        if changed:
            assert state.failures[0].code == "changed_link"
            reader.issue_details.assert_not_awaited()
        else:
            assert not state.failures
            reader.issue_details.assert_awaited_once()
    reader.catalog.assert_not_awaited()


@pytest.mark.parametrize("failed", ["locg", "metron_api"])
async def test_series_sync_mixed_retry_does_not_read_successful_sources(
    mixed, sec_db, sec_app, monkeypatch, failed
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.locg_cache import LocgStore
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    good = MetadataFetch(
        status=SourceStatus.OK,
        data=issue_row(
            issue_number_text="18", issue_number_key="18", page_count=32, description="Primary"
        ),
    )
    metron = AsyncMock(
        return_value=good if failed == "locg" else MetadataFetch(status=SourceStatus.TIMEOUT)
    )
    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    if failed == "locg":
        store = LocgStore(sec_db)

        async def unverified(*args):
            await store.finish(await store.reserve("Issue details"), 200)
            return None

        reader.issue_details.side_effect = unverified
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), artwork, sec_app.state.locg_discovery)
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None)
    await queue.step(sid)
    await queue.step(sid)
    async with sec_db.begin() as db:
        progress = await sync.status(db, sid)
        assert progress.can_retry and progress.review == 1
        (problem,) = progress.failures
        if failed == "locg":
            assert problem.code == "unverified_response" and "HTTP 200" in problem.message
        else:
            assert problem.code == "timeout" and "Metron" in problem.provider
        await sync.control(db, sid, progress.run_id, "retry")
    metron.reset_mock()
    metron.return_value = good
    reader.reset_mock()
    reader.issue_details.side_effect = None
    await queue.step(sid)
    assert metron.await_count == int(failed == "metron_api")
    assert reader.issue_details.await_count == int(failed == "locg")
    artwork.queue_added.assert_awaited_once()
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert progress.phase == "finished" and not progress.review
        issue = await db.get(Issue, iid)
        assert issue.page_count == 32 and issue.description == "Primary"


@pytest.mark.parametrize("limit", ["5 MiB", "2 MiB"])
async def test_series_sync_reports_oversized_issue_without_recommending_resume(
    book, series_run, limit
):
    from pullbox.providers.metadata.locg import LocgDetailTooLargeError, LocgResponseLimitError

    reader, _, _ = book
    reader.issue_details.side_effect = (
        LocgDetailTooLargeError()
        if limit == "5 MiB"
        else LocgResponseLimitError("LOCG catalog exceeded 2 MiB.")
    )
    progress = await series_run()
    (problem,) = progress.failures
    assert problem.code == "response_too_large"
    assert limit in problem.message and "Settings" not in problem.message
    assert not problem.retryable and not progress.can_retry and not progress.locg_access
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("offset", [1, 0, -1])
async def test_series_sync_reads_locg_details_regardless_of_store_date(
    book, series_run, sec_db, offset
):
    from datetime import UTC, datetime, timedelta

    reader, _, iid = book
    day = datetime.now(UTC).date() + timedelta(days=offset)
    page = reader.catalog.return_value
    variant, issue = page.items
    reader.catalog.return_value = page.model_copy(
        update={"items": (variant, issue.model_copy(update={"store_date": day}))}
    )
    reader.issue_details.return_value = IssueDetails(page_count=28, release_date=day.isoformat())
    progress = await series_run()
    reader.issue_details.assert_awaited_once()
    assert reader.issue_details.await_args.args[1].id == issue.id
    assert progress.review == 0 and not progress.locg_access
    assert not progress.locg_unreleased and not progress.locg_examples
    async with sec_db() as db:
        saved = await db.get(Issue, iid)
        assert saved.store_date == day
        assert saved.page_count == 28


@pytest.mark.parametrize(
    ("status", "confirmed", "reason"),
    [
        (403, True, "challenge"),
        (403, False, "denied"),
        (403, None, "denied"),
        (401, None, "denied"),
        (None, None, "unverified"),
    ],
)
async def test_series_sync_reports_locg_hold_not_bad_link(
    book, series_run, status, confirmed, reason
):
    from pullbox.providers.metadata.locg import LocgDeniedError

    reader, _, _ = book
    reader.issue_details.side_effect = LocgDeniedError(
        status, "Not for display", challenge_confirmed=confirmed
    )
    progress = await series_run()
    reader.issue_details.assert_awaited_once()
    assert not progress.review and not progress.examples
    assert progress.locg_access == reason and not progress.locg_unreleased
    assert "Not for display" not in progress.model_dump_json()


@pytest.mark.parametrize("metron_ok", [True, False])
async def test_series_sync_persisted_challenge_preserves_other_source_outcomes(
    mixed, sec_db, monkeypatch, metron_ok
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.locg_cache import LocgStore
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    store = LocgStore(sec_db)
    await store.finish(
        await store.reserve("Issue details"), 403, hold=True, challenge_confirmed=True
    )
    held = await store.diagnostics()

    async def metron(self, source, external_id):
        if not metron_ok:
            return MetadataFetch(status=SourceStatus.NOT_FOUND)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                issue_number_text="18",
                issue_number_key="18",
                page_count=36,
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    queue = sync.SeriesSyncQueue(
        sec_db, AsyncMock(), AsyncMock(), LocgDiscovery(reader, store=store)
    )
    async with sec_db.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None)
    await queue.step(sid)
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert progress.locg_access == "challenge" and progress.done == 1
        assert progress.review == int(not metron_ok)
        assert (await db.get(Issue, iid)).page_count == (36 if metron_ok else None)
    assert await store.diagnostics() == held and not reader.mock_calls


async def test_series_sync_after_restart_uses_cached_catalog_for_upcoming_issue(book, sec_db):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.services.locg_cache import LocgStore

    reader, sid, iid = book
    store = LocgStore(sec_db)
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    page = reader.catalog.return_value
    variant, issue = page.items
    reader.issue_details.return_value = IssueDetails(
        page_count=32, release_date=tomorrow.isoformat()
    )
    await store.save_page(
        page.model_copy(
            update={
                "items": (
                    variant.model_copy(update={"store_date": DAY}),
                    issue.model_copy(update={"store_date": tomorrow}),
                )
            }
        ),
        "catalog",
    )
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).cover_date = DAY
        await sync.enqueue(db, sid, "test", linked=False, before=None)
    queue = sync.SeriesSyncQueue(
        sec_db, AsyncMock(), AsyncMock(), LocgDiscovery(reader, store=store)
    )
    await queue.step(sid)
    async with sec_db() as db:
        progress = await sync.status(db, sid)
        assert not progress.locg_unreleased and not progress.review
        assert (await db.get(Issue, iid)).page_count == 32
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()
    assert reader.issue_details.await_args.args[1].id == issue.id

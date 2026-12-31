"""An explicit LOCG lookup supplies the shared Issue editor without changing other fields."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.database import get_session_factory
from pullbox.models import Issue, LibraryFile, LibraryRoot, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, IssueDetails, LocgDiscovery, Publication
from pullbox.services.locg_cache import LocgStore
from tests.e2e.test_issue_credit_editor import expect_credits


@pytest.mark.e2e
def test_explicit_locg_choice_and_saved_source(authed_page, seeded_server, monkeypatch):
    from tests.unit.test_locg_contents import story
    from tests.unit.test_locg_issue_editor import detail

    async def links():
        async with get_session_factory().begin() as db:
            attrs = dict(
                identity_namespace="locg",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add(SeriesExternalIdentity(series_id=1, external_id="42", **attrs))
            db.add(IssueExternalIdentity(issue_id=2, external_id="4", **attrs))

    seeded_server.run_on_server(links())
    reader = AsyncMock()
    # Match the eight raw catalog pages on 8585. Variant rows count toward
    # offsets but must never trigger their own detail requests.
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=i,
            more=True,
            lazy=True,
            items=(Publication(id=10 + i, title="Batman #2", variant_of=4),),
        )
        for i in range(7)
    ] + [
        CatalogPage(
            series_id=42,
            offset=7,
            lazy=True,
            items=(Publication(id=4, title="Batman #2", slug="batman-2"),),
        )
    ]
    reader.issue_details.return_value = IssueDetails(
        page_count=28,
        price="$4.99",
        description="Another summary",
        contents=detail(
            '<section id="stories">'
            + story(2, "Text Story", "Other")
            + story(1, "Story", "Batman")
            + "</section>"
        ).contents,
    )
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    fetch = dialog.get_by_role("button", name="Fetch provider values")
    expect(fetch).to_be_enabled()
    expect(dialog.get_by_text("LOCG: No issue details cached", exact=False)).to_be_visible()
    reader.catalog.assert_not_awaited()
    posts = []
    page.on(
        "request",
        lambda req: (
            posts.append(req.post_data_json)
            if req.url.endswith("/metadata-editor/sources") and req.method == "POST"
            else None
        ),
    )
    fetch.click()
    expect(dialog.get_by_text("Provider comparison finished.", exact=True)).to_be_visible(
        timeout=8000
    )
    prices = dialog.get_by_label("New Cover prices", exact=True)
    price_menu = dialog.get_by_role("button", name="Compare Cover prices sources")
    price_menu.click()
    dialog.get_by_role("menuitem", name="LOCG: $4.99").click()
    expect(prices).to_have_value("")
    dialog.get_by_role("button", name="Cancel price selection").click()
    expect(prices).to_have_value("")
    price_menu.click()
    dialog.get_by_role("menuitem", name="LOCG: $4.99").click()
    dialog.get_by_role("button", name="4.99 USD", exact=True).click()
    expect(prices).to_have_value("4.99 USD")
    compare = dialog.get_by_role("button", name="Compare Catalog page count sources")
    compare.click(timeout=6000)
    dialog.get_by_role("menuitem", name="LOCG: 28").click(timeout=5000)
    field = dialog.get_by_label("New Catalog page count", exact=True)
    expect(field).to_have_value("28")
    expect(dialog.get_by_text("2 unsaved changes", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Compare Title sources", exact=True).click(timeout=5000)
    dialog.get_by_role("menuitem", name="LOCG (story title): Part 1").click(timeout=5000)
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Part 1")
    expect(dialog.get_by_text("3 unsaved changes", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    page.reload()
    expect(page.get_by_test_id("issue-detail-subtitle")).to_have_text("Part 1")
    edit.click()
    expect(dialog.get_by_text("Saved source: LOCG", exact=True)).to_have_count(3)
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Part 1")
    title_menu = dialog.get_by_role("button", name="Compare Title sources", exact=True)
    title_menu.click()
    expect(dialog.get_by_role("menuitem", name="LOCG (story title): Part 1")).to_be_visible()
    title_menu.click()
    expect(prices).to_have_value("4.99 USD")
    expect(field).to_have_value("28")
    assert [call.args[1] for call in reader.catalog.await_args_list] == list(range(8))
    assert posts[0] == {} and len(posts) == 8 and all(p.get("locg_cursor") for p in posts[1:])
    reader.issue_details.assert_awaited_once()
    fetch.click()
    expect(dialog.get_by_text("Using cached issue details.", exact=False)).to_be_visible()
    reader.issue_details.assert_awaited_once()
    credits = dialog.get_by_role("button", name="Compare Creator credits sources")
    expect(credits).not_to_be_visible()
    reader.issue_details.return_value = IssueDetails(
        page_count=28, credits=[{"name": "Jo", "role": "Cover Colorist"}]
    )
    dialog.get_by_role("button", name="Refresh LOCG", exact=True).click()
    expect(fetch).to_be_enabled()
    assert posts[-1] == {"locg_refresh": True}
    assert reader.issue_details.await_count == 2
    credits.click(timeout=5000)
    dialog.get_by_role("menuitem", name="LOCG: Jo").click()
    expect_credits(dialog, ("Jo", "cover colorist"))
    assert not errors


@pytest.mark.e2e
@pytest.mark.parametrize("with_comic", [False, True], ids=["library", "paired-xml"])
def test_cached_locg_appearances_and_credits_save_and_reopen(
    authed_page, seeded_server, monkeypatch, tmp_path, with_comic
):
    path = tmp_path.resolve() / "example.cbz"
    if with_comic:
        with ZipFile(path, "w") as comic:
            comic.writestr("page.jpg", b"original page")
            comic.writestr("ComicInfo.xml", "<ComicInfo><Number>2</Number></ComicInfo>")

    async def seed():
        factory = get_session_factory()
        async with factory.begin() as db:
            series = Series(title="Cached appearances", sort_title="cached appearances")
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=2, issue_number_text="2")
            db.add(issue)
            await db.flush()
            sid, iid = series.id, issue.id
            attrs = dict(
                identity_namespace="locg",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add(SeriesExternalIdentity(series_id=sid, external_id=str(1000 + sid), **attrs))
            db.add(IssueExternalIdentity(issue_id=iid, external_id=str(1000 + iid), **attrs))
            if with_comic:
                root = LibraryRoot(name="Managed", path=str(path.parent))
                series.path = str(path.parent)
                db.add(root)
                await db.flush()
                db.add(
                    LibraryFile(
                        issue_id=iid,
                        library_root_id=root.id,
                        file_path=str(path),
                        file_name=path.name,
                        file_format="cbz",
                        file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
                        file_size=path.stat().st_size,
                    )
                )
        store = LocgStore(factory)
        await store.save_detail(
            1000 + sid,
            Publication(id=1000 + iid, title="Cached appearances #2", slug="cached-appearances-2"),
            IssueDetails(
                characters=("Batman", "Robin"),
                credits=[
                    {"name": "Jo", "role": "Writer"},
                    {"name": "Kai", "role": "Artist, Cover"},
                    {"name": "Rae", "role": "Cover Colorist"},
                ],
                universes=[{"name": "Earth", "designation": "001"}, {"name": "Earth-Prime"}],
            ),
            datetime.now(UTC),
        )
        return store, iid

    reader = AsyncMock()
    store, iid = seeded_server.run_on_server(seed())
    discovery = LocgDiscovery(reader, store=store)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/issues/{iid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    edit.click()
    dialog.get_by_role("button", name="Compare Creator credits sources").click(timeout=5000)
    dialog.get_by_role("menuitem", name="LOCG: Jo").click()
    appearances = dialog.get_by_role("region", name="Appearances", exact=True)
    expect(appearances.get_by_role("heading", name="Appearances")).to_be_visible()
    expect(extra).to_have_attribute("aria-expanded", "false")
    for label in ("Characters", "Teams", "Locations", "Universes"):
        expect(appearances.get_by_role("group", name=label, exact=True)).to_be_visible()
    for label, source in (("Characters", "LOCG:"), ("Universes", "LOCG (character cards):")):
        appearances.get_by_role("button", name=f"Compare {label} sources").click(timeout=5000)
        dialog.get_by_role("menuitem", name=source).click()

    def check_values():
        expect_credits(
            dialog, ("Jo", "writer"), ("Kai", "artist, cover"), ("Rae", "cover colorist")
        )
        cast = dialog.get_by_role("list", name="Issue characters")
        expect(cast.get_by_role("listitem")).to_have_count(2)
        expect(cast.locator("li > div > span")).to_have_text(["Batman", "Robin"])
        expect(dialog.get_by_label("Universe name 1", exact=True)).to_have_value("Earth")
        expect(dialog.get_by_label("Universe designation 1", exact=True)).to_have_value("001")
        expect(dialog.get_by_label("Universe name 2", exact=True)).to_have_value("Earth-Prime")
        expect(dialog.get_by_label("Universe designation 2", exact=True)).to_have_value("")

    check_values()
    dialog.get_by_role("button", name="Save changes").click()
    if with_comic:
        dialog.get_by_role("button", name="Apply selected changes").click(timeout=5000)
        expect(dialog.get_by_text("Library and comic file saved.", exact=True)).to_be_visible(
            timeout=30000
        )
        with ZipFile(path) as comic:
            assert comic.read("page.jpg") == b"original page"
            ci = ElementTree.fromstring(comic.read("ComicInfo.xml"))
            mi = ElementTree.fromstring(comic.read("MetronInfo.xml"))
            assert ci.findtext("CoverArtist") == "Kai, Rae"
            assert ci.find("Colorist") is None
            assert {
                c.findtext("Creator"): [r.text for r in c.findall("Roles/Role")]
                for c in mi.findall("Credits/Credit")
            } == {"Jo": ["Writer"], "Kai": ["Artist", "Cover"], "Rae": ["Cover"]}
    else:
        expect(dialog).to_be_hidden()
    page.reload()
    edit.click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    check_values()
    extra.click()
    expect(dialog.get_by_label("New Scan information", exact=True)).to_be_visible()
    check_values()
    expect(dialog.get_by_text("Saved source: LOCG", exact=True)).to_have_count(3)
    assert not reader.mock_calls


@pytest.mark.e2e
@pytest.mark.parametrize("close_early", [False, True])
def test_locg_progress_is_bounded_and_keeps_other_choices(authed_page, seeded_server, close_early):
    page = authed_page
    calls = []
    pending = []

    def reply(route):
        if route.request.method == "GET":
            route.fulfill(json={"sources": [], "can_fetch": True})
            return
        calls.append(route.request.post_data_json)
        step = len(calls)
        rows = []
        if step == 1:
            rows.append({"source": "metron_api", "label": "Metron", "values": {"page_count": "32"}})
        if step == 2 and close_early:
            pending.append(route)
            return
        if step <= 8:
            rows.append(
                {
                    "source": "locg",
                    "label": "LOCG",
                    "values": {},
                    "locg_cursor": str(step) * 64,
                    "notice": f"Checked {step * 50} catalog entries.",
                }
            )
        elif step == 9:
            rows.append(
                {"source": "locg", "label": "LOCG", "status": "ok", "values": {"page_count": "28"}}
            )
        route.fulfill(json={"sources": rows, "can_fetch": True})

    page.route("**/issues/2/metadata-editor/sources", reply)
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    fetch = dialog.get_by_role("button", name="Fetch provider values")
    fetch.click()
    if close_early:
        expect(dialog.get_by_text("LOCG: Checked 50 catalog entries.")).to_be_visible()
        expect(fetch).to_be_disabled()
        expect(dialog.get_by_text("Checking the next LOCG catalog page…")).to_be_visible()
        dialog.get_by_role("button", name="Close editor").click()
        expect(dialog).to_be_hidden()
        pending[0].fulfill(
            json={
                "sources": [
                    {"source": "locg", "label": "LOCG", "values": {}, "locg_cursor": "2" * 64}
                ],
                "can_fetch": True,
            }
        )
        edit.click()
        expect(fetch).to_be_enabled()
        assert len(calls) == 2
        return
    more = dialog.get_by_role("button", name="Continue LOCG lookup")
    expect(more).to_be_enabled()
    expect(dialog.get_by_text("LOCG: Checked 400 catalog entries.")).to_be_visible()
    assert len(calls) == 8
    more.click()
    expect(fetch).to_be_enabled()
    assert calls == [{}] + [{"locg_cursor": str(i) * 64} for i in range(1, 9)]
    dialog.get_by_role("button", name="Compare Catalog page count sources").click()
    for name in ("Metron: 32", "LOCG: 28"):
        expect(dialog.get_by_role("menuitem", name=name)).to_be_visible()


@pytest.mark.e2e
def test_cached_release_and_explicit_full_detail(authed_page, seeded_server, monkeypatch):
    from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache

    async def prepare():
        factory = get_session_factory()
        async with factory.begin() as db:
            attrs = dict(
                identity_namespace="locg",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add(SeriesExternalIdentity(series_id=2, external_id="43", **attrs))
            db.add(IssueExternalIdentity(issue_id=5, external_id="5", **attrs))
            now = datetime.now(UTC)
            db.add(
                WhatsNewReleaseCache(
                    cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                    cache_key="release:editor",
                    fetched_at=now,
                    last_successful_refresh_at=now,
                    payload={
                        "issues": [
                            {
                                "locg_issue_id": 5,
                                "issue_number": "2",
                                "series": {"title": "Saga", "locg_series_id": 43},
                                "title": "Saga #2",
                                "locg_url": "https://leagueofcomicgeeks.com/comic/5/saga-2",
                                "store_date": "2026-03-11",
                                "price": "4.99",
                                "currency": "USD",
                                "community_rating": 4.4,
                            }
                        ]
                    },
                )
            )
        return LocgStore(factory)

    store = seeded_server.run_on_server(prepare())
    reader = AsyncMock()
    reader.issue_details.return_value = IssueDetails(page_count=28)
    discovery = LocgDiscovery(reader, store=store)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/issues/5")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(
        dialog.get_by_text("Using cached What's New release values only.", exact=False)
    ).to_be_visible()
    dialog.get_by_role("button", name="Fetch provider values").click()
    expect(dialog.get_by_text("Provider comparison finished.", exact=True)).to_be_visible()
    assert not reader.mock_calls
    for label, value in (("Store date", "2026-03-11"), ("Cover prices", "4.99 USD")):
        dialog.get_by_role("button", name=f"Compare {label} sources").click()
        dialog.get_by_role("menuitem", name=f"LOCG (What's New): {value}").click()
        expect(dialog.get_by_label(f"New {label}", exact=True)).to_have_value(value)
    dialog.get_by_role("button", name="Additional file fields", exact=True).click()
    dialog.get_by_role("button", name="Compare Community rating sources").click()
    dialog.get_by_role("menuitem", name="LOCG (What's New): 4.4").click()
    field = dialog.get_by_label("New Community rating", exact=True)
    expect(field).to_have_value("4.4")
    dialog.get_by_role("button", name="Refresh LOCG", exact=True).click()
    expect(dialog.get_by_role("button", name="Compare Catalog page count sources")).to_be_visible()
    expect(field).to_have_value("4.4")
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_awaited_once()


@pytest.mark.e2e
@pytest.mark.parametrize("confirmed", [True, False])
def test_locg_settings_after_denial(authed_page, seeded_server, monkeypatch, confirmed):
    from pullbox.core import metadata_proxy

    class IsolatedStore(LocgStore):
        # The seeded browser server is shared across the two denial cases.
        kind = f"test-locg-hold-{confirmed}"

    async def denied():
        store = IsolatedStore(get_session_factory())
        started = await store.reserve("Issue details")
        await store.finish(started, 403, hold=True, challenge_confirmed=confirmed)
        return store

    store = seeded_server.run_on_server(denied())
    reader = AsyncMock()
    discovery = LocgDiscovery(reader, store=store)
    monkeypatch.setattr(locg_links, "configured_discovery", lambda request: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/settings?tab=metadata")
    card = page.get_by_test_id("locg-diagnostics")
    expect(card).to_contain_text("1 of 120")
    expect(card).to_contain_text("24 hours")
    expect(card).to_contain_text("HTTP 403")
    if confirmed:
        expect(card).to_contain_text("Cloudflare confirmed a browser challenge")
        expect(card).to_contain_text("Browser verification required")
    else:
        expect(card).to_contain_text("Access denied")
        expect(card).to_contain_text("No challenge was confirmed")
        expect(card).not_to_contain_text("Browser verification required")
    expect(card).to_contain_text("Live lookups off")
    expect(card.get_by_role("button", name="Resume LOCG")).to_have_count(0)
    monkeypatch.setattr(
        metadata_proxy,
        "_active",
        metadata_proxy.ProxySettings(enabled=True, host="proxy.test", locg=True),
    )
    page.reload()
    expect(card).to_contain_text("Live lookups paused")
    button = card.get_by_role("button", name="Resume LOCG")
    expect(button).to_be_disabled()
    card.get_by_role("checkbox", name="I confirmed access is restored").check()
    button.click()
    expect(card.get_by_text("Live lookups resumed", exact=False)).to_be_visible()
    expect(card.get_by_text("Enabled via metadata proxy")).to_be_visible()
    usage = seeded_server.run_on_server(store.diagnostics())
    assert not usage.hold and usage.used == 1
    assert not reader.mock_calls

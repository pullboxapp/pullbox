"""A search still in flight must not own the user's chosen local arc or reading order."""

import asyncio
import re
from dataclasses import dataclass, field
from threading import Event

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata import sources
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking, _running_live_server
from tests.e2e.test_gcd_arc_fallback_lifecycle import saved_arc, validate_dump
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.unit.test_gcd_local_arcs import arc_dump
from tests.unit.test_metron_source import envelope, source

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    with _running_live_server() as url:
        yield url


@dataclass
class HeldArc:
    started: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)
    queries: list[str] = field(default_factory=list)

    async def respond(self, request):
        assert request.url.path == "/api/arc/"
        self.queries.append(request.url.params["name"])
        self.started.set()
        assert await asyncio.to_thread(self.release.wait, 8)
        return httpx.Response(200, json=envelope([{"id": 4, "name": "Civil War [Marvel]"}]))


@pytest.fixture
def remote(authed_page, seeded_server, tmp_path, monkeypatch):
    held = HeldArc()
    monkeypatch.setattr(sources, "_metron", lambda _: source(held.respond))
    page = authed_page
    page.goto(seeded_server + "/settings?tab=metadata")
    metron = page.get_by_test_id("metron-access")
    metron.get_by_label("Enable Metron").check()
    metron.get_by_label("Metron API token", exact=True).fill(f"{TOKEN}-{tmp_path.name}")
    save_metron(page)
    validate_dump(page, arc_dump(tmp_path / "catalog.db"))
    try:
        yield held
    finally:
        held.release.set()


def start_search(page, url, remote, *, source=""):
    page.goto(url + "/story-arcs/add" + (f"?source={source}" if source else ""))
    query = page.get_by_test_id("story-arc-catalog-search-input")
    query.fill("Civil War")
    query.press("Enter")
    assert remote.started.wait(4)


def early_matches(page):
    interim = page.get_by_test_id("story-arc-local-matches")
    expect(interim).to_be_visible(timeout=2500)
    expect(interim.get_by_role("status")).to_contain_text("still searching")
    expect(interim.get_by_test_id("story-arc-result-card")).to_have_count(2)
    expect(page.get_by_test_id("story-arc-add-gauges")).to_be_hidden()
    expect(page.get_by_test_id("story-arc-add-footer-dock")).to_be_hidden()
    return interim


def test_completed_arc_results_restore_totals_and_keep_namespaces(
    authed_page, seeded_server, remote
):
    page = authed_page
    start_search(page, seeded_server, remote)
    interim = early_matches(page)
    assert_no_axe_violations(
        page, name="pending-local-arc-results", include=[".pending-local-matches"]
    )
    held_routes = []
    page.route("**/story-arcs/catalog/gcd_local/5", lambda route: held_routes.append(route))
    interim.get_by_role("link", name="Preview members of Civil War [Other publisher]").click()
    indicator = page.get_by_text("Loading story arc members", exact=True).filter(visible=True)
    expect(indicator).to_be_visible()
    remote.release.set()
    final = page.get_by_test_id("story-arc-add-results")
    expect(final.get_by_test_id("story-arc-result-card")).to_have_count(3)
    expect(final.locator("#arc-result-metron_api-4")).to_contain_text("Metron")
    expect(final.locator("#arc-result-gcd_local-4")).to_contain_text("GCD")
    expect(page.get_by_test_id("story-arc-add-gauge-results")).to_contain_text("3")
    expect(page.get_by_test_id("story-arc-add-footer-dock")).to_be_visible()
    expect(interim).to_have_count(0)
    expect(indicator).to_be_visible()
    assert len(held_routes) == 1
    held_routes.pop().continue_()
    page.wait_for_url("**/story-arcs/catalog/gcd_local/5", timeout=4000)
    assert remote.queries == ["Civil War"]


def test_open_and_save_local_arc_during_search(authed_page, seeded_server, remote):
    page = authed_page
    page.add_init_script("""document.addEventListener('htmx:beforeRequest', ({detail}) => {
      if (detail.target?.id === 'story-arc-add-results') {
        detail.xhr.addEventListener('loadend', () => { window.originalSearchEnded = true; });
      }
    });""")
    start_search(page, seeded_server, remote)
    interim = early_matches(page)
    preview = interim.get_by_role("link", name="Preview members of Civil War [Marvel]", exact=True)
    expect(preview).to_have_attribute("href", "/story-arcs/catalog/gcd_local/4")
    expect(
        interim.get_by_role("link", name="Preview members of Civil War [Other publisher]")
    ).to_have_attribute("href", "/story-arcs/catalog/gcd_local/5")
    preview.press("Enter")
    page.wait_for_url("**/story-arcs/catalog/gcd_local/4", timeout=3500)
    form = page.get_by_test_id("story-arc-catalog-add-form")
    expect(form.locator("[data-provider-issue-id]")).to_have_count(3)
    form.get_by_role("button", name="Move Other series #1 down", exact=True).click()
    form.get_by_role("checkbox", name="Skip #13b in this arc", exact=True).check()
    remote.release.set()
    page.wait_for_function("window.originalSearchEnded === true", timeout=4000)
    expect(page).to_have_url(re.compile(r"/story-arcs/catalog/gcd_local/4$"))
    form.get_by_label("Library root for new series").click()
    page.get_by_role("option", name=re.compile("E2E Library")).click()
    form.get_by_role("button", name="Add Story Arc", exact=True).click()
    expect(
        page.get_by_text("Story arc added with your reviewed reading order.", exact=False)
    ).to_be_visible()
    expect(page).to_have_url(re.compile(r"/story-arcs/\d+$"))
    identifier = int(page.url.split("?")[0].rsplit("/", 1)[1])
    saved_source, members = _run_async_blocking(saved_arc(identifier))
    assert saved_source == "gcd_local"
    assert [(issue, skipped) for issue, skipped, _, _ in members] == [
        ("10", False),
        ("15", False),
        ("11", True),
    ]
    assert remote.queries == ["Civil War"]


def test_remote_only_arc_search_does_not_read_local_matches(authed_page, seeded_server, remote):
    page = authed_page
    requests = []
    page.clock.install()
    page.on("request", lambda r: requests.append(r.url))
    start_search(page, seeded_server, remote, source="metron_api")
    page.clock.fast_forward(1000)
    expect(page.get_by_test_id("story-arc-local-matches")).to_be_hidden()
    remote.release.set()
    expect(
        page.get_by_test_id("story-arc-add-results").get_by_test_id("story-arc-result-card")
    ).to_have_count(1)
    assert not any("story-arcs/local-preview" in url for url in requests)


def test_back_from_early_preview_restores_the_search(authed_page, seeded_server, remote):
    page = authed_page
    start_search(page, seeded_server, remote)
    interim = early_matches(page)
    interim.get_by_role("link", name="Preview members of Civil War [Other publisher]").click()
    page.wait_for_url("**/story-arcs/catalog/gcd_local/5")
    remote.release.set()
    page.go_back()
    expect(page).to_have_url(re.compile(r"/story-arcs/add\?q=Civil(?:\+|%20)War(?:&source=)?$"))
    expect(page.get_by_test_id("story-arc-catalog-search-input")).to_have_value("Civil War")
    expect(
        page.get_by_test_id("story-arc-add-results").get_by_test_id("story-arc-result-card")
    ).to_have_count(3)
    expect(page.get_by_test_id("story-arc-preview-loading")).to_be_hidden()
    page.go_forward()
    page.wait_for_url("**/story-arcs/catalog/gcd_local/5")

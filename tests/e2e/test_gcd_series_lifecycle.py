"""Follow a production-shaped GCD series from Settings into the library, without a dump."""

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.providers.metadata import gcd_thumbnail, sources
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
from tests.e2e.conftest import _running_live_server
from tests.e2e.pages.series_detail import background_refresh
from tests.e2e.test_gcd_api_settings import TOKEN, save
from tests.e2e.test_gcd_api_settings import gcd_flag as gcd_flag
from tests.e2e.test_gcd_api_settings import gcd_page as gcd_page
from tests.e2e.whats_new_upgrade import legacy_snapshot, seed_v130
from tests.unit.test_gcd_api_v2 import issue_row, series_row

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module", params=["fresh", "upgrade-v1.3"])
def live_server(browser_name, request):
    baseline = None

    def populate(db, root):
        nonlocal baseline
        folder, original = seed_v130(db, root)
        baseline = db, folder, original

    with _running_live_server(
        before_migration=populate if request.param == "upgrade-v1.3" else None
    ) as url:
        yield url
        if baseline:
            db, folder, original = baseline
            assert legacy_snapshot(db, folder) == original


@pytest.fixture
def gcd_wire(monkeypatch):
    ticket = "https://files1.comics.org/img/gcd/covers_by_id/753/w400/753511.jpg?verify=test"
    issues = [{**issue_row(), "cover_url": ticket}, issue_row(765610, "2")]
    calls = []

    def upstream(request):
        assert request.headers["authorization"] == f"Token {TOKEN}"
        assert request.url.host == "www.comics.org"
        path = request.url.path
        calls.append(path)
        if path == "/api/v2/series/":
            assert request.url.params["name"] == "Badrock"
            payload = {"count": 1, "results": [series_row()], "next": None}
        elif path == "/api/v2/series/50494/":
            payload = series_row()
        else:
            assert path == "/api/v2/issues/"
            assert request.url.params["series"] == "50494"
            assert request.url.params["variant_of"] == "false"
            thumbnail = request.url.params["page_size"] == "1"
            payload = {
                "count": 2,
                "results": issues[:1] if thumbnail else issues,
                "next": str(request.url.copy_set_param("page", "2")) if thumbnail else None,
            }
        return httpx.Response(200, json=payload)

    def cdn(request):
        assert str(request.url) == ticket
        assert "authorization" not in request.headers and "cookie" not in request.headers
        image = io.BytesIO()
        Image.new("RGB", (400, 600), "blue").save(image, format="JPEG")
        return httpx.Response(
            200, headers={"Content-Type": "image/jpeg"}, stream=httpx.ByteStream(image.getvalue())
        )

    monkeypatch.setattr(
        sources,
        "GcdApiV2Source",
        lambda token: GcdApiV2Source(token, transport=httpx.MockTransport(upstream)),
    )
    monkeypatch.setattr(gcd_thumbnail, "cover_transport", lambda: httpx.MockTransport(cdn))
    return calls


async def identities(series_id, server_loop):
    assert asyncio.get_running_loop() is server_loop, "query the pool on its owning server loop"
    async with get_session_factory()() as session:
        return (
            await session.execute(
                select(Issue.id, IssueExternalIdentity.external_id)
                .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
                .where(
                    Issue.series_id == series_id, IssueExternalIdentity.identity_namespace == "gcd"
                )
                .order_by(Issue.issue_number)
            )
        ).all()


@pytest.mark.parametrize("gcd_flag", ["stable-default"], indirect=True)
def test_settings_to_series_refresh_without_a_local_dump(
    gcd_page, seeded_server, gcd_wire, request
):
    page = gcd_page
    card = page.get_by_test_id("gcd-api-access")
    card.get_by_label("Enable GCD API", exact=True).check()
    card.get_by_label("GCD API token", exact=True).fill(TOKEN)
    save(page)
    assert not gcd_wire
    page.get_by_test_id("header-add-action").click()
    page.get_by_test_id("add-series-source-select").get_by_role("button").click()
    page.get_by_role("option", name="GCD API", exact=True).click()
    query = page.get_by_test_id("add-series-search-input")
    query.fill("Badrock")
    query.press("Enter")
    result = page.get_by_test_id("add-series-result-card")
    expect(result.get_by_test_id("add-series-result-title")).to_have_text("Badrock (1995)")
    cover = result.locator("[data-metadata-series-cover]")
    expect(cover).to_be_visible()
    expect(cover).to_have_js_property("naturalWidth", 160)
    assert "verify=" not in page.content()
    result.get_by_role("button", name="Add", exact=True).click()
    dialog = page.get_by_test_id("add-series-dialog")
    if request.node.callspec.params["live_server"] == "upgrade-v1.3":
        expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_disabled()
        retry = dialog.get_by_role("button", name="Retry preview", exact=True)
        prior_reads = gcd_wire.copy()
        with page.expect_response("**/api/v1/config/library-roots") as checked:
            retry.click()
        assert checked.value.ok
        expect(dialog.get_by_role("alert")).to_contain_text("managed")
        expect(dialog.get_by_role("button", name="Add series", exact=True)).to_be_disabled()
        assert gcd_wire == prior_reads
        settings = dialog.get_by_role("link", name="Configure library roots", exact=False)
        expect(settings).to_be_visible()
        with page.expect_popup() as popup:
            settings.click()
        media = popup.value
        root = media.get_by_test_id("settings-media-library-root-1")
        role = root.get_by_role("checkbox", name="Allow Library to receive managed files")
        if not role.is_checked():
            role.locator("..").click()
        root.get_by_test_id("settings-media-library-root-make-default").click()
        expect(root.get_by_text("Default managed destination", exact=True)).to_be_visible()
        media.close()
        retry.click()
    expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text("2 issues")
    with page.expect_response("**/api/v1/series") as added:
        dialog.get_by_role("button", name="Add series", exact=True).click()
    assert added.value.status == 201, added.value.text()
    record = added.value.json()
    result.get_by_test_id("add-series-existing-title-link").click()
    expect(page).to_have_url(f"{seeded_server}/series/{record['id']}")
    before = seeded_server.run_on_server(identities(record["id"], seeded_server.loop))
    assert [external for _, external in before] == ["765609", "765610"]
    gcd_wire.clear()
    run = background_refresh(page, record["id"])
    assert set(gcd_wire) >= {"/api/v2/series/50494/", "/api/v2/issues/"}
    expect(page.get_by_test_id("series-detail-issues-summary")).to_contain_text("2 total")
    assert seeded_server.run_on_server(identities(record["id"], seeded_server.loop)) == before
    table = page.get_by_test_id("series-detail-issues-table")
    for number, (issue_id, _) in enumerate(before, 1):
        table.get_by_role("link", name=f"#{number}", exact=True).click()
        expect(page).to_have_url(f"{seeded_server}/issues/{issue_id}")
        page.go_back()
    folder = Path(record["path"])
    if request.node.callspec.params["live_server"] == "fresh":
        assert run["sidecar_counts"] == {"updated": 1, "current": 0, "blocked": 0}
        assert list(folder.iterdir()) == [folder / "series.json"]
        metadata = json.loads((folder / "series.json").read_bytes())["pullbox"]["snapshot"]
        assert metadata["values"]["title"] == "Badrock"
        assert metadata["values"]["issue_count"] == 2
    else:
        assert run["sidecar_outcome"] is None
        assert not list(folder.iterdir())

"""A failed local link-list read must not imply that stored identities are missing."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(
    ("kind", "path", "identity"),
    [("series", "/series/27", "ComicVine 2727"), ("issue", "/issues/37", None)],
)
def test_retry_saved_links_reads_library_without_relinking(
    authed_page, upgraded_library, kind, path, identity
):
    page = authed_page
    url, (db, folder, original) = upgraded_library
    requests = []
    writes = []

    def record_write(req):
        if req.method == "POST" and (
            "/metadata-links" in req.url or "/refresh-metadata" in req.url
        ):
            writes.append(req.url)

    page.on("request", record_write)

    def intercept(route):
        requests.append(route.request.method)
        if len(requests) <= 2:
            route.fulfill(status=503, content_type="text/html", body="internal fixture diagnostic")
        else:
            route.continue_()

    page.route(f"**/api/v1{path}/metadata-links", intercept)
    if kind == "issue":
        page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + path)
    card = page.get_by_test_id(f"{kind}-metadata-links")
    link = card.get_by_role("button", name="Link provider", exact=True)
    empty = card.get_by_text("No verified provider links yet.", exact=True)
    retry = card.get_by_role("button", name="Retry loading links")
    for attempt in range(2):
        expect(card.get_by_role("alert")).to_contain_text("Could not load saved provider links.")
        expect(empty).to_be_hidden()
        expect(link).to_be_disabled()
        expect(card).not_to_contain_text("internal fixture diagnostic")
        if kind == "issue":
            expect(card.get_by_role("button", name="Refresh metadata")).to_be_disabled()
        if attempt == 0:
            assert_no_axe_violations(
                page,
                name=f"{kind}-links-read-error",
                include=[f'[data-testid="{kind}-metadata-links"]'],
            )
        retry.focus()
        with page.expect_response(f"**/api/v1{path}/metadata-links") as read:
            retry.press("Enter")
        assert read.value.status == (503 if attempt == 0 else 200)
    expect(retry).to_be_hidden()
    expect(link).to_be_enabled()
    expect(link).to_be_focused()
    if identity is None:
        expect(empty).to_be_visible()
    else:
        expect(card).to_contain_text(identity)
        expect(empty).to_be_hidden()
    assert requests == ["GET"] * 3 and not writes
    assert legacy_snapshot(db, folder) == original

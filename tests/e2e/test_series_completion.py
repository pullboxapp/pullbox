"""Both entry points share one server-reviewed, non-acquiring completion dialog."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Series
from pullbox.models.series import IssueCatalogState
from pullbox.ui import series_routes

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("search", [True, False])
def test_review_cancel_and_confirm_partial_series(authed_page, seeded_server, monkeypatch, search):
    async def seed():
        async with get_session_factory().begin() as session:
            series = await session.get(Series, 1)
            series.issue_catalog_state = IssueCatalogState.PARTIAL
            series.metadata_source = "comicvine_partial"

    seeded_server.run_on_server(seed())
    context = series_routes.load_add_series_search_context

    async def results(*args, **kwargs):
        data = await context(*args, **kwargs)
        data["search_results"] = [
            dict(
                title="Example",
                external_id="42",
                library_series_id=1,
                dom_id="example",
                already_added=True,
                can_complete=True,
                source="comicvine_local",
                source_label="Comic Vine Local",
                issue_count=101,
                cover_url=None,
            )
        ]
        return data

    monkeypatch.setattr(series_routes, "load_add_series_search_context", results)
    page = authed_page
    page.set_viewport_size({"width": 390 if search else 1110, "height": 740})
    endpoint = "**/api/v1/series/1/completion"
    calls = []
    selected = {"source": "comicvine_local", "external_id": "42"}

    def preview(route):
        assert route.request.headers.get("x-csrf-token")
        assert route.request.post_data_json == (selected if search else {})
        route.fulfill(
            json={
                **selected,
                "title": "Example",
                "source_label": "Comic Vine Local",
                "existing": 1,
                "additions": [str(n) for n in range(2, 102)],
                "token": "a" * 64,
            }
        )

    def apply(route):
        calls.append(route.request.post_data_json)
        if len(calls) == 1:
            route.fulfill(status=409, json={"detail": "The catalog changed."})
        else:
            route.fulfill(json={"id": 1, "added": 100})

    page.route(endpoint + "/preview", preview)
    page.route(endpoint, apply)
    page.goto(f"{seeded_server}/series/" + ("add" if search else "1"))
    button = page.get_by_role("button", name="Complete series", exact=True)
    button.click()
    modal = page.get_by_role("dialog", name="Complete series")
    expect(modal).to_be_visible()
    expect(modal).to_contain_text("#101")
    expect(modal).to_contain_text("Skipped")
    assert modal.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()
    expect(button).to_be_focused()
    assert not calls
    button.click()
    confirm = modal.get_by_role("button", name="Add 100 issues")
    expect(confirm).to_be_in_viewport()
    confirm.click()
    expect(modal.get_by_role("alert")).to_contain_text("The catalog changed.")
    expect(confirm).not_to_be_visible()
    modal.get_by_role("button", name="Retry preview").click()
    with page.expect_navigation():
        confirm.click()
    assert calls == [{**selected, "token": "a" * 64}] * 2
    assert page.url.endswith("/series/1")

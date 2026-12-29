"""Exercise the browser's native XHR timeout without a multi-minute test sleep."""

import asyncio
from threading import Event
from unittest.mock import patch

from fastapi import HTTPException
from playwright.sync_api import Locator, Page, expect


def assert_preview_times_out(page: Page, link: Locator) -> None:
    page.evaluate("""() => {
        window.previewReadDeadlines = [];
        function observe({detail: {elt, xhr}}) {
            if (!elt.getAttribute('href')?.startsWith('/story-arcs/catalog/')) return;
            document.removeEventListener('htmx:beforeSend', observe);
            window.previewReadDeadlines.push(xhr.timeout);
            if (xhr.timeout > 0) xhr.timeout = 750;
        }
        document.addEventListener('htmx:beforeSend', observe);
    }""")

    # WebKit stops the native XHR clock while Playwright holds a route. Stall
    # the disposable server instead, before it can consult a catalog provider.
    release = Event()

    async def stall(*args, **kwargs):
        assert await asyncio.to_thread(release.wait, 10)
        raise HTTPException(status_code=504)

    selector = link.get_attribute("hx-indicator")
    assert selector
    indicator = page.locator(selector)
    with patch("pullbox.ui.story_arc_source_routes.fetch_current_arc_catalog", side_effect=stall):
        try:
            link.press("Enter")
            expect(indicator).to_be_visible()
            expect(indicator.get_by_text("Loading story arc members", exact=True)).to_be_visible()
            assert page.evaluate("window.previewReadDeadlines") == [150000]
            expect(
                page.get_by_text("Loading Story Arc members timed out. Try the preview again.")
            ).to_be_visible()
            expect(indicator).to_be_hidden()
        finally:
            release.set()

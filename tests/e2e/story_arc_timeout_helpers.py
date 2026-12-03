"""Exercise the browser's native XHR timeout without a multi-minute test sleep."""

from playwright.sync_api import Page


def observe_preview_deadline(page: Page) -> None:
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

"""Exercise the first available action in a freshly loaded Story Arc review."""

from playwright.sync_api import Locator, Page


def delay_review_binding(page: Page) -> None:
    # Widen the interval between a normal HTMX swap and its event bindings.
    page.evaluate("htmx.config.defaultSettleDelay = 2000")


def submit_review(button: Locator, review: str, *, keyboard: bool = False) -> None:
    page = button.page
    with page.expect_request(
        lambda req: (
            req.is_navigation_request() or (req.method == "POST" and "/story-arcs/" in req.url)
        )
    ) as submission:
        if keyboard:
            button.press("Enter")
        else:
            button.click()
    request = submission.value
    assert not request.is_navigation_request(), "Review form submitted outside its modal"
    assert request.method == "POST"
    assert request.headers["hx-request"] == "true"
    assert request.headers["hx-target"] == f"arc-{review}-review-content"
    assert request.headers["x-csrf-token"]

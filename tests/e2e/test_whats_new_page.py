"""Browser regressions for the What's New table sorting contract."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.services import whats_new_refresh_queue
from tests.e2e.conftest import wait_for_htmx

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module", autouse=True)
def isolated_release_feed():
    # Do not race a real upstream startup refresh against the seeded public feed.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(whats_new_refresh_queue, "refresh_whats_new_cache_if_needed", AsyncMock())
        yield


def _run_async_blocking(coro):  # type: ignore[no-untyped-def]
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: dict[str, object] = {}
    error: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - bubbles to caller
            error["exc"] = exc

    import threading

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()

    if "exc" in error:
        raise error["exc"]
    return result.get("value")


def _release_summary(
    *,
    locg_issue_id: int,
    display_title: str,
    series_title: str,
    series_id: int,
    publisher_name: str,
    publisher_id: int,
    price: float,
    issue_number: str,
    currency: str | None = "USD",
) -> dict[str, object]:
    return {
        "locg_issue_id": locg_issue_id,
        "locg_url": f"https://leagueofcomicgeeks.com/comic/{locg_issue_id}/{series_title.lower().replace(' ', '-')}-{issue_number}",
        "title": display_title,
        "display_title": display_title,
        "issue_number": issue_number,
        "store_date": "2026-05-20",
        "price": price,
        "currency": currency,
        "community_rating": 4.0,
        "community_counts": {"pull": 1000},
        "variant_count": 0,
        "cover_url": "https://cdn.example.com/test-cover.jpg",
        "series": {
            "title": series_title,
            "locg_series_id": series_id,
            "locg_url": f"https://leagueofcomicgeeks.com/comics/series/{series_id}/{series_title.lower().replace(' ', '-')}",
            "start_year": 2026,
            "volume": "2026",
        },
        "publisher": {
            "name": publisher_name,
            "locg_publisher_id": publisher_id,
            "excluded": False,
            "excluded_reason": None,
        },
    }


async def _seed_whats_new_current_week(issues: list[dict[str, object]] | None = None) -> None:
    from sqlalchemy import delete

    from pullbox.database import get_session_factory

    factory = get_session_factory()
    async with factory() as session:
        await session.execute(delete(WhatsNewReleaseCache))
        session.add(
            WhatsNewReleaseCache(
                cache_key="current-week:2026-05-20",
                cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                store_date=date(2026, 5, 20),
                payload={
                    "store_date": "2026-05-20",
                    "count": len(issues) if issues is not None else 4,
                    "last_updated": "2026-05-19T12:15:00+00:00",
                    "issues": issues
                    if issues is not None
                    else [
                        _release_summary(
                            locg_issue_id=260001,
                            display_title="Atlas Deluxe #1",
                            series_title="Atlas Deluxe",
                            series_id=960001,
                            publisher_name="Zenith Press",
                            publisher_id=501,
                            price=9.99,
                            currency="CAD",
                            issue_number="1",
                        ),
                        _release_summary(
                            locg_issue_id=260002,
                            display_title="Budget Hero #1",
                            series_title="Budget Hero",
                            series_id=960002,
                            publisher_name="Bravo Press",
                            publisher_id=502,
                            price=0.00,
                            issue_number="1",
                        ),
                        _release_summary(
                            locg_issue_id=260003,
                            display_title="Midnight Flight #1",
                            series_title="Midnight Flight",
                            series_id=960003,
                            publisher_name="Alpha Comics",
                            publisher_id=503,
                            price=4.99,
                            issue_number="1",
                        ),
                        _release_summary(
                            locg_issue_id=260004,
                            display_title="Omega Patrol #1",
                            series_title="Omega Patrol",
                            series_id=960004,
                            publisher_name="Alpha Comics",
                            publisher_id=503,
                            price=4.99,
                            issue_number="1",
                        ),
                    ],
                },
                fetched_at=datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
                last_successful_refresh_at=datetime(2026, 5, 19, 12, 0, tzinfo=UTC),
            )
        )
        await session.commit()


def _visible_release_titles(page) -> list[str]:  # type: ignore[no-untyped-def]
    titles = page.locator(
        "[data-testid='whats-new-current-list-view'] [data-testid='whats-new-release-row'] .series-mission-control-name"
    )
    return [title.strip() for title in titles.all_inner_texts()]


class TestWhatsNewPage:
    def test_release_titles_open_only_the_displayed_edition(self, authed_page, seeded_server):
        base = "https://leagueofcomicgeeks.com/comic/3745229/absolute-batman-beyond-ark-m-1"
        variant = "https://leagueofcomicgeeks.com/comic/3500000/example-2?variant=3500002"

        def release(issue_id, title, number, url):
            return _release_summary(
                locg_issue_id=issue_id,
                display_title=title,
                series_title="Edition test",
                series_id=910001,
                publisher_name="Test Press",
                publisher_id=15,
                price=4.99,
                issue_number=number,
            ) | {"locg_url": url}

        rows = [
            release(3453326, "Absolute Batman #1 Cover B", "1", base + "?variant=3453326"),
            release(3745229, "Absolute Batman #1", "1", base),
            release(3500002, "Example #2 Cover B", "2", variant),
            release(3500003, "Example #3", "3", variant),
            release(
                3500034,
                "Example #3 Cover B",
                "3",
                "https://leagueofcomicgeeks.com/comic/3500003/example-3?variant=3500034",
            ),
        ]
        _run_async_blocking(_seed_whats_new_current_week(rows))
        page = authed_page
        page.context.route("https://leagueofcomicgeeks.com/**", lambda r: r.fulfill(body="Edition"))
        page.goto(f"{seeded_server}/whats-new")
        table = page.get_by_test_id("whats-new-current-release-table")
        # The malformed #3 link cannot hide its independently verified cover.
        expect(table.get_by_test_id("whats-new-release-row")).to_have_count(4)
        expect(table.get_by_role("link", name="Example #3 Cover B", exact=True)).to_have_attribute(
            "href", "https://leagueofcomicgeeks.com/comic/3500003/example-3?variant=3500034"
        )
        expect(table.get_by_text("Absolute Batman #1 Cover B", exact=True)).to_have_count(0)
        for title, destination in [("Absolute Batman #1", base), ("Example #2 Cover B", variant)]:
            with page.expect_popup() as opened:
                table.get_by_role("link", name=title, exact=True).click()
            expect(opened.value).to_have_url(destination)
            opened.value.close()
        expect(table.get_by_text("Example #3", exact=True)).to_be_visible()
        expect(table.get_by_role("link", name="Example #3", exact=True)).to_have_count(0)

    def test_stale_cache_refresh_button_queues_refresh(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        _run_async_blocking(_seed_whats_new_current_week())
        refresh_requests: list[dict[str, str]] = []

        def handle_refresh(route) -> None:  # type: ignore[no-untyped-def]
            refresh_requests.append(route.request.headers)
            route.fulfill(
                status=202,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "queued",
                        "message": "What's New refresh queued.",
                    }
                ),
            )

        authed_page.route("**/api/v1/whats-new/refresh", handle_refresh)
        authed_page.goto(f"{seeded_server}/whats-new")
        authed_page.wait_for_load_state("networkidle")

        refresh_button = authed_page.get_by_test_id("whats-new-refresh-now")
        assert refresh_button.is_visible()
        assert refresh_button.is_enabled()
        assert refresh_button.inner_text().strip() == "Refresh now"

        refresh_button.click()
        authed_page.wait_for_function(
            """
            () => {
              const button = document.querySelector("[data-testid='whats-new-refresh-now']");
              return !!button && button.disabled && button.textContent.includes("Refreshing");
            }
            """,
            timeout=5000,
        )

        assert len(refresh_requests) == 1
        assert refresh_requests[0].get("x-csrf-token")

    def test_pagination_resets_whats_new_content_scroll_to_top(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        _run_async_blocking(_seed_whats_new_current_week())

        authed_page.goto(f"{seeded_server}/whats-new?per_page=1")
        authed_page.wait_for_load_state("networkidle")

        scroll_state = authed_page.evaluate(
            """() => {
                const content = document.getElementById("content");
                const results = document.getElementById("whats-new-results-body");
                if (!content || !results) {
                    return null;
                }

                const spacer = document.createElement("div");
                spacer.setAttribute("data-testid", "whats-new-scroll-spacer");
                spacer.style.height = "2400px";
                results.appendChild(spacer);
                content.scrollTop = 480;
                content.dispatchEvent(new Event("scroll"));

                return {
                    before: content.scrollTop,
                    height: content.scrollHeight,
                    clientHeight: content.clientHeight,
                };
            }"""
        )

        assert scroll_state is not None
        assert scroll_state["before"] > 0

        authed_page.locator("#pagination-next").click()
        wait_for_htmx(authed_page)

        after_scroll = authed_page.evaluate(
            """() => {
                const content = document.getElementById("content");
                return content ? content.scrollTop : window.scrollY;
            }"""
        )

        assert "page=2" in authed_page.url
        assert after_scroll == 0

    def test_pagination_next_advances_whats_new_results(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        _run_async_blocking(_seed_whats_new_current_week())

        authed_page.goto(f"{seeded_server}/whats-new?per_page=1")
        authed_page.wait_for_load_state("networkidle")

        assert _visible_release_titles(authed_page) == ["Atlas Deluxe #1"]

        authed_page.locator("#pagination-next").click()
        wait_for_htmx(authed_page)

        assert "page=2" in authed_page.url
        assert "per_page=1" in authed_page.url
        assert _visible_release_titles(authed_page) == ["Budget Hero #1"]

    def test_same_header_click_toggles_whats_new_sort_direction(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        _run_async_blocking(_seed_whats_new_current_week())

        authed_page.goto(f"{seeded_server}/whats-new")
        authed_page.wait_for_load_state("networkidle")

        price_header = authed_page.locator("[data-testid='whats-new-sort-price']").first

        price_header.click()
        wait_for_htmx(authed_page)

        assert "sort=price" in authed_page.url
        assert _visible_release_titles(authed_page)[:2] == [
            "Budget Hero #1",
            "Midnight Flight #1",
        ]
        assert authed_page.locator("#whats-new-sort-input").input_value() == "price"

        price_header = authed_page.locator("[data-testid='whats-new-sort-price']").first
        rows = authed_page.get_by_test_id("whats-new-release-row")
        assert (
            rows.filter(has_text="Atlas Deluxe #1").get_by_text("CAD 9.99", exact=True).is_visible()
        )
        assert rows.filter(has_text="Budget Hero #1").get_by_text("$0.00", exact=True).is_visible()
        price_header.click()
        wait_for_htmx(authed_page)

        assert "sort=-price" in authed_page.url
        assert _visible_release_titles(authed_page)[:2] == [
            "Atlas Deluxe #1",
            "Midnight Flight #1",
        ]
        assert authed_page.locator("#whats-new-sort-input").input_value() == "-price"

    def test_repeated_sort_clicks_keep_latest_server_sort_active(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        _run_async_blocking(_seed_whats_new_current_week())
        authed_page.goto(f"{seeded_server}/whats-new")
        authed_page.wait_for_load_state("networkidle")

        authed_page.locator("[data-testid='whats-new-sort-release']").first.click()
        wait_for_htmx(authed_page)

        assert "sort=-release" in authed_page.url
        assert _visible_release_titles(authed_page)[:2] == [
            "Omega Patrol #1",
            "Midnight Flight #1",
        ]
        assert authed_page.locator("#whats-new-sort-input").input_value() == "-release"

        authed_page.locator("[data-testid='whats-new-sort-release']").first.click()
        wait_for_htmx(authed_page)

        assert "sort=release" in authed_page.url
        assert _visible_release_titles(authed_page)[:2] == [
            "Atlas Deluxe #1",
            "Budget Hero #1",
        ]
        assert authed_page.locator("#whats-new-sort-input").input_value() == "release"

        authed_page.locator("[data-testid='whats-new-sort-price']").first.click()
        wait_for_htmx(authed_page)

        assert "sort=price" in authed_page.url
        assert _visible_release_titles(authed_page)[0] == "Budget Hero #1"
        assert authed_page.locator("#whats-new-sort-input").input_value() == "price"

        authed_page.locator("[data-testid='whats-new-sort-publisher']").first.click()
        wait_for_htmx(authed_page)

        assert "sort=publisher" in authed_page.url
        assert _visible_release_titles(authed_page)[:2] == [
            "Midnight Flight #1",
            "Omega Patrol #1",
        ]
        assert authed_page.locator("#whats-new-sort-input").input_value() == "publisher"

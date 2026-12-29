"""Focused E2E coverage for the Pull List page."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from pullbox.database import get_session_factory
from pullbox.models import Issue, IssueStatus, Series
from pullbox.models.pending_match import PendingMatch
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.pages.base import BasePage
from tests.e2e.test_whats_new_page import isolated_release_feed  # noqa: F401

pytestmark = pytest.mark.e2e


class TestPullListPage:
    """Behavior-first E2E coverage for /pull-list."""

    def test_paused_chapter_opens_only_its_own_intervention_queue(self, authed_page, seeded_server):
        async def seed():
            async with get_session_factory().begin() as session:
                series = Series(
                    title="Paused chapter", sort_title="Paused chapter", monitored=False
                )
                arc = StoryArc(name="Linked chapters", monitored=True)
                session.add_all([series, arc])
                await session.flush()
                issue = Issue(series_id=series.id, issue_number=65, status=IssueStatus.SKIPPED)
                session.add(issue)
                await session.flush()
                session.add(
                    IssueStoryArc(
                        story_arc_id=arc.id,
                        issue_id=issue.id,
                        sequence_number=1,
                        source_ordinal=1,
                        resolution_state=StoryArcResolutionState.RESOLVED,
                    )
                )
                session.add(
                    PendingMatch(
                        issue_id=issue.id,
                        release_title="Paused chapter #65",
                        download_url="https://example.test/pull-list",
                        confidence="medium",
                    )
                )
                return series.id, arc.id, issue.id

        async def cleanup():
            async with get_session_factory().begin() as session:
                await session.execute(delete(PendingMatch).where(PendingMatch.issue_id == iid))
                await session.execute(delete(StoryArc).where(StoryArc.id == aid))
                await session.execute(delete(Issue).where(Issue.id == iid))
                await session.execute(delete(Series).where(Series.id == sid))

        sid, aid, iid = _run_async_blocking(seed())
        try:
            page = authed_page
            view = BasePage(page, seeded_server)
            view.navigate("/pull-list?per_page=50")
            row = page.get_by_test_id(f"pull-list-row-{sid}")
            expect(row).to_have_count(0)
            page.get_by_test_id("pull-list-arcs-link").click()
            view.wait_for_query_param("filter", "arcs")
            expect(row.get_by_role("link", name="Linked chapters")).to_have_attribute(
                "href", f"/story-arcs/{aid}"
            )
            expect(row.get_by_test_id(f"pull-list-search-{sid}")).to_be_disabled()
            view.select_dropdown_option("pull-list-filter-select", "review")
            view.wait_for_query_param("filter", "review")
            expect(row.get_by_role("link", name="Paused chapter #65")).to_have_attribute(
                "href", f"/issues/{iid}"
            )
            assert view.dropdown_value("pull-list-per-page-select") == "50"
            row.get_by_role("link", name="Review matches in Intervention").click()
            expect(page.get_by_test_id("intervention-queue-results")).to_have_attribute(
                "data-intervention-total", "1"
            )
        finally:
            _run_async_blocking(cleanup())

    def test_per_page_selection_updates_results_and_url(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        pull_list = BasePage(authed_page, seeded_server)
        pull_list.navigate("/pull-list")
        pull_list.dropdown("pull-list-per-page-select").wait_for(state="visible", timeout=5000)

        pull_list.select_dropdown_option("pull-list-per-page-select", "50")
        pull_list.wait_for_query_param("per_page", "50")
        pull_list.wait_for_htmx()

        assert pull_list.dropdown_value("pull-list-per-page-select") == "50"
        assert authed_page.locator("[data-testid='pull-list-results-body']").first.is_visible()

    def test_resume_preview_cancel_and_pause_refresh_the_header(self, authed_page, seeded_server):
        async def seed():
            async with get_session_factory().begin() as session:
                series = Series(title="Resume sample", sort_title="Resume sample", monitored=False)
                session.add(series)
                await session.flush()
                for number in (1, 2):
                    session.add(
                        Issue(
                            series_id=series.id,
                            issue_number=number,
                            status=IssueStatus.SKIPPED,
                            manual_skip=number == 2,
                        )
                    )
                return series.id

        async def cleanup(sid):
            async with get_session_factory().begin() as session:
                await session.execute(delete(Issue).where(Issue.series_id == sid))
                await session.execute(delete(Series).where(Series.id == sid))

        sid = _run_async_blocking(seed())
        try:
            page = authed_page
            view = BasePage(page, seeded_server)
            view.navigate("/pull-list")
            gauge = page.get_by_test_id("pull-list-gauge-series").locator("span")
            expect(gauge).to_be_visible()
            before = int(gauge.text_content())
            button = page.get_by_test_id(f"pull-list-toggle-monitor-{sid}")

            def select_filter(value: str) -> None:
                view.select_dropdown_option("pull-list-filter-select", value)
                view.wait_for_query_param("filter", value)
                # The replacement row is visible before HTMX attaches its click handlers.
                expect(page.locator("#pull-list-results-body.htmx-settling")).to_have_count(0)

            select_filter("paused")
            button.click()
            dialog = page.locator("#pb-confirm-dialog")
            expect(dialog).to_contain_text("1 issue will become Wanted.")
            expect(dialog).to_contain_text("Eligible for automatic search now: 1")
            page.keyboard.press("Escape")
            expect(button).to_be_focused()
            expect(gauge).to_have_text(str(before))
            button.click()
            with page.expect_response(f"**/pull-list/{sid}/monitoring") as resume:
                dialog.get_by_role("button", name="Resume monitoring").click()
            assert resume.value.ok
            expect(gauge).to_have_text(str(before + 1))
            expect(button).to_have_count(0)
            select_filter("wanted")
            with page.expect_response(f"**/pull-list/{sid}/monitoring") as pause:
                button.click()
            assert pause.value.ok
            expect(button).to_have_count(0)
            expect(gauge).to_have_text(str(before))
        finally:
            _run_async_blocking(cleanup(sid))

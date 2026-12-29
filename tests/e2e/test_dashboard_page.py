"""Focused browser coverage for the mission-control dashboard."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from pullbox.database import get_session_factory
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.e2e.conftest import _run_async_blocking, run_htmx_ajax_and_wait
from tests.e2e.pages.dashboard import DashboardPage

pytestmark = pytest.mark.e2e


class TestDashboardPage:
    """Behavior-first E2E checks for the dashboard shell."""

    def test_dashboard_renders_mission_control_regions(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        assert dashboard.page_root.is_visible()
        assert dashboard.mission_control.is_visible()
        assert dashboard.gauge("completion").is_visible()
        assert dashboard.gauge("monitored").is_visible()
        assert dashboard.gauge("wanted").is_visible()
        assert dashboard.gauge("downloads").is_visible()
        assert dashboard.gauge("health").is_visible()
        assert dashboard.scoreboard.is_visible()
        assert dashboard.alerts.is_visible()
        assert dashboard.first_alert_sys_led.is_visible()
        sys_led_styles = dashboard.first_alert_sys_led.evaluate(
            """el => {
                const s = window.getComputedStyle(el);
                return {
                    backgroundColor: s.backgroundColor,
                    boxShadow: s.boxShadow,
                };
            }"""
        )
        assert sys_led_styles["backgroundColor"] != "rgba(0, 0, 0, 0)"
        assert sys_led_styles["boxShadow"] != "none"
        assert dashboard.download_exceptions_panel.is_visible()
        assert dashboard.first_download_exception_sys_led.is_visible()
        assert dashboard.recent_activity.is_visible()
        assert dashboard.footer_dock.is_visible()
        assert authed_page.get_by_text("Updated just now").count() == 0

    def test_dashboard_briefing_refresh_keeps_shell_stable(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        run_htmx_ajax_and_wait(
            authed_page,
            "/htmx/dashboard/briefing",
            "#dashboard-mission-control-region",
        )

        assert dashboard.page_root.is_visible()
        assert dashboard.mission_control.is_visible()
        assert dashboard.scoreboard.is_visible()
        assert dashboard.alerts.is_visible()

    def test_attention_refresh_keeps_one_table_and_footer_on_mobile(
        self, authed_page, seeded_server: str
    ) -> None:  # type: ignore[no-untyped-def]
        authed_page.set_viewport_size({"width": 390, "height": 844})
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        async def set_job(present: bool) -> None:
            async with get_session_factory().begin() as session:
                if present:
                    session.add(
                        UtilityJob(
                            id="dashboard-test",
                            job_type=JobType.FILE_METADATA,
                            display_name="Dashboard test job",
                            state=JobState.COMPLETED,
                            completed_at=datetime.now(UTC).isoformat(),
                            warning_count=1,
                        )
                    )
                else:
                    await session.execute(
                        delete(UtilityJob).where(UtilityJob.id == "dashboard-test")
                    )

        row = authed_page.get_by_test_id("dashboard-activity-utility-dashboard-test")
        _run_async_blocking(set_job(True))
        try:
            run_htmx_ajax_and_wait(
                authed_page, "/htmx/dashboard/priorities", "#dashboard-attention-region"
            )
            expect(row).to_contain_text("Partial")
            href = row.get_by_role("link").get_attribute("href")
            assert href == "/utilities?tab=history#utility-job-dashboard-test"
            history = authed_page.request.get(seeded_server + href)
            assert history.ok and 'id="utility-job-dashboard-test"' in history.text()
        finally:
            _run_async_blocking(set_job(False))
        authed_page.locator("#dashboard-attention-region.htmx-settling").wait_for(state="detached")
        with authed_page.expect_response("**/htmx/dashboard/priorities", timeout=5000):
            authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(row).to_have_count(0)
        for region in ("attention", "scoreboard", "mission-control", "recent-activity"):
            assert authed_page.locator(f"#dashboard-{region}-region").count() == 1
        assert authed_page.get_by_test_id("dashboard-alerts").count() == 1
        assert authed_page.get_by_test_id("dashboard-download-exceptions").count() == 1
        assert authed_page.get_by_test_id("dashboard-footer-dock").count() == 1
        assert dashboard.gauge("monitored").is_visible()
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    def test_only_visible_dashboard_polls_once_per_interval(
        self, authed_page, seeded_server: str
    ) -> None:  # type: ignore[no-untyped-def]
        page = authed_page
        page.clock.install()
        DashboardPage(page, seeded_server).goto()
        page.evaluate("""() => {
            window.dashboardPolls = [];
            document.addEventListener('htmx:beforeRequest', event => {
                const path = event.detail.requestConfig.path;
                if (path.startsWith('/htmx/dashboard/')) window.dashboardPolls.push(path);
            });
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
        }""")
        page.clock.fast_forward(31000)
        assert page.evaluate("window.dashboardPolls") == []
        page.evaluate("""() => {
            delete document.hidden;
            localStorage.setItem('pullbox-live-updates', 'paused');
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.clock.fast_forward(31000)
        assert page.evaluate("window.dashboardPolls") == []
        page.evaluate("localStorage.removeItem('pullbox-live-updates')")
        with page.expect_response("**/htmx/dashboard/priorities", timeout=5000):
            page.clock.fast_forward(31000)
        assert page.evaluate("window.dashboardPolls") == ["/htmx/dashboard/priorities"]

    def test_dashboard_download_exceptions_refresh_keeps_shell_stable_after_sidebar_toggle(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        authed_page.locator("[data-testid='sidebar-collapse-toggle']").click()
        authed_page.wait_for_function(
            """() => {
                const button = document.querySelector("[data-testid='sidebar-collapse-toggle']");
                return button && button.getAttribute("data-tip") === "Expand sidebar";
            }""",
            timeout=5000,
        )
        authed_page.locator("[data-testid='sidebar-collapse-toggle']").click()
        authed_page.wait_for_function(
            """() => {
                const button = document.querySelector("[data-testid='sidebar-collapse-toggle']");
                return button && button.getAttribute("data-tip") === "Collapse sidebar";
            }""",
            timeout=5000,
        )

        run_htmx_ajax_and_wait(
            authed_page,
            "/htmx/dashboard/download-exceptions-panel",
            "#dashboard-download-exceptions-region",
        )

        assert authed_page.locator("[data-testid='app-header']").count() == 1
        assert dashboard.page_root.is_visible()
        assert dashboard.download_exceptions_panel.is_visible()
        assert dashboard.recent_activity.is_visible()

    def test_dashboard_recent_activity_refresh_keeps_shell_stable(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        run_htmx_ajax_and_wait(
            authed_page,
            "/htmx/dashboard/recent-activity",
            "#dashboard-recent-activity-region",
        )

        assert dashboard.page_root.is_visible()
        assert dashboard.recent_activity.is_visible()
        assert dashboard.footer_dock.is_visible()

    def test_dashboard_header_uses_plain_page_header_rail(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        mission_box = dashboard.mission_control.bounding_box()
        scoreboard_box = dashboard.scoreboard.bounding_box()
        styles = dashboard.mission_control.evaluate(
            """el => {
                const s = window.getComputedStyle(el);
                return {
                    borderTopWidth: s.borderTopWidth,
                    borderRadius: s.borderTopLeftRadius,
                    boxShadow: s.boxShadow,
                };
            }"""
        )

        assert mission_box is not None
        assert scoreboard_box is not None
        assert abs(mission_box["x"] - scoreboard_box["x"]) < 2
        assert (
            abs(
                (mission_box["x"] + mission_box["width"])
                - (scoreboard_box["x"] + scoreboard_box["width"])
            )
            < 2
        )
        assert styles["borderTopWidth"] == "0px"
        assert styles["borderRadius"] == "0px"
        assert styles["boxShadow"] == "none"

    def test_dashboard_gauges_align_inline_with_header_copy_on_desktop(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        authed_page.set_viewport_size({"width": 1440, "height": 1200})

        dashboard = DashboardPage(authed_page, seeded_server)
        dashboard.goto()

        title_box = dashboard.mission_title_block.bounding_box()
        gauges_box = dashboard.mission_gauges.bounding_box()
        summary_box = dashboard.mission_summary.bounding_box()

        assert title_box is not None
        assert gauges_box is not None
        assert summary_box is not None
        assert gauges_box["x"] > title_box["x"] + title_box["width"] - 1
        assert abs(gauges_box["y"] - title_box["y"]) < 24
        assert gauges_box["x"] + gauges_box["width"] <= summary_box["x"] + summary_box["width"] + 1

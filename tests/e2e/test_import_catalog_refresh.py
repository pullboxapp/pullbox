"""From import results a user can finish a partial catalog without another import."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models.import_job import (
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.series import IssueCatalogState, Series
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_series_refresh_priority import _linked_catalogs, _priority_controls
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library

pytestmark = pytest.mark.e2e


def test_import_results_partial_catalog_to_explicit_refresh(
    authed_page, upgraded_library, tmp_path, monkeypatch
):
    page = authed_page
    url, (db_path, folder, original) = upgraded_library
    catalog = _linked_catalogs(db_path, tmp_path, monkeypatch)
    _priority_controls(page, url, catalog)(True)

    async def seed():
        async with get_session_factory().begin() as session:
            series = await session.get(Series, 27)
            series.issue_catalog_state = IssueCatalogState.PARTIAL
            job = ImportJob(
                source_path="/imports/legacy",
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.COMPLETED,
            )
            session.add(job)
            await session.flush()
            session.add(
                ImportedSeries(
                    import_job_id=job.id,
                    series_id=series.id,
                    status=ImportSeriesStatus.IMPORTED,
                    raw_series_name=series.title,
                )
            )
            return job.id

    job_id = _run_async_blocking(seed())
    results_url = f"{url}/import?tab=collection&resume_job_id={job_id}&resume_step=5"
    page.goto(results_url)
    results = page.get_by_test_id("import-collection-results")
    expect(results).to_contain_text("1 series has an incomplete issue list")
    expect(results.get_by_role("button", name="Check status")).to_have_count(0)
    results.get_by_role("link", name="Review follow-up").click()
    card = page.get_by_test_id("import-follow-up-metadata")
    card.get_by_role("link", name="Legacy Series", exact=True).click()
    banner = page.get_by_test_id("series-detail-catalog-state-banner")
    expect(banner).to_contain_text("Issue catalog is incomplete")
    with (
        page.expect_navigation(wait_until="domcontentloaded"),
        page.expect_response("**/series/27/refresh") as refresh,
    ):
        banner.get_by_role("button", name="Refresh metadata").click()
    assert refresh.value.ok, refresh.value.text()
    expect(banner).to_have_count(0)
    page.goto(results_url)
    expect(results).to_contain_text("The import finished cleanly.")
    expect(results.get_by_role("link", name="Review follow-up")).to_have_count(0)
    assert legacy_snapshot(db_path, folder) == original


@pytest.mark.parametrize("theme", ["light", "dark", "tron"])
def test_catalog_follow_up_pages_and_archive(authed_page, upgraded_library, playwright, theme):
    page = authed_page
    url, _ = upgraded_library

    async def seed():
        async with get_session_factory().begin() as session:
            jobs = [
                ImportJob(
                    source_path="/imports/catalog-pages",
                    source_type=ImportSourceType.FILESYSTEM,
                    status=status,
                )
                for status in (ImportJobStatus.COMPLETED, ImportJobStatus.SCANNING)
            ]
            session.add_all(jobs)
            await session.flush()
            for index in range(26):
                series = Series(
                    title=f"Catalog example {index:02}",
                    sort_title="shared sort key",
                    issue_catalog_state=IssueCatalogState.PARTIAL,
                )
                session.add(series)
                await session.flush()
                session.add(
                    ImportedSeries(
                        import_job_id=jobs[0].id,
                        series_id=series.id,
                        status=ImportSeriesStatus.IMPORTED,
                        raw_series_name=series.title,
                    )
                )
            return jobs[0].id, jobs[1].id

    job_id, active_id = _run_async_blocking(seed())
    endpoint = f"{url}/import/{job_id}/catalog-review"
    follow_up = f"{url}/import?tab=follow-up&job_id={job_id}"
    page.add_init_script(f"localStorage.setItem('pullbox-theme', '{theme}')")
    page.goto(follow_up)
    card = page.get_by_test_id("import-follow-up-metadata")
    links = card.get_by_role("link")
    expect(links).to_have_text([f"Catalog example {index:02}" for index in range(25)])
    assert_no_axe_violations(
        page,
        name=f"catalog follow-up {theme}",
        include=["[data-testid='import-follow-up-metadata']"],
    )
    card.locator("#catalog-review-pagination-next").click()
    expect(links).to_have_text(["Catalog example 25"])
    expect(page).to_have_url(follow_up)
    card.locator("#catalog-review-pagination-prev").click()
    expect(links).to_have_count(25)
    assert "Catalog example 25" in page.request.get(f"{endpoint}?page=99").text()
    assert page.request.get(f"{endpoint}?page=0").status == 422
    assert page.request.get(f"{url}/import/{active_id}/catalog-review").status == 404
    anonymous = playwright.request.new_context()
    try:
        response = anonymous.get(endpoint, max_redirects=0)
        assert response.status in {302, 303, 307, 401, 403}
        assert "Catalog example" not in response.text()
    finally:
        anonymous.dispose()

    async def archive():
        async with get_session_factory().begin() as session:
            job = await session.get(ImportJob, job_id)
            job.archived_at = datetime.now(UTC)

    _run_async_blocking(archive())
    assert page.request.get(endpoint).status == 404
    receipt = page.request.get(f"{url}/import/{job_id}/results-partial")
    assert receipt.ok
    assert "26 series have incomplete issue lists" in receipt.text()
    assert "Review follow-up</a>" not in receipt.text()
    assert "Open Follow-up to refresh" not in receipt.text()

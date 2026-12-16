"""The explicit cached-results option is sufficient for LOCG-only issues."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import IssueDetails, Publication
from pullbox.services.locg_cache import LocgStore

pytestmark = pytest.mark.e2e


async def _seed():
    factory = get_session_factory()
    async with factory.begin() as db:
        series = Series(title="Cache only", sort_title="Cache only")
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=18, issue_number_text="18")
        db.add(issue)
        await db.flush()
        sid, iid = series.id, issue.id
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id=str(sid), **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id=str(iid), **attrs))
    await LocgStore(factory).save_detail(
        sid,
        Publication(id=iid, title="Cache only #18", slug="cache-only-18"),
        IssueDetails(page_count=28, credits=[{"name": "Lee", "role": "Writer"}]),
        datetime.now(UTC),
    )
    return sid


@pytest.mark.parametrize(("group", "expected"), [("pages", "28"), ("credits", "Lee (writer)")])
def test_review_and_fill_cached_locg_field(
    authed_page, seeded_server, monkeypatch, group, expected
):
    settings = get_settings().model_copy(update={"metadata_locg_experimental_enabled": True})
    monkeypatch.setattr("pullbox.services.metadata_enrichment.get_settings", lambda: settings)
    sid = seeded_server.run_on_server(_seed())
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}&groups={group}")
    tool = page.get_by_test_id("utilities-enrichment-page")
    expect(tool).to_contain_text("0 suggested values")
    page.get_by_label("Local catalog", exact=True).click()
    page.get_by_role("option", name="Local catalogs + cached API results").click()
    expect(tool.get_by_text("No requests are sent to LOCG.", exact=False)).to_be_visible()
    page.get_by_role("button", name="Update preview").click()
    table = page.get_by_role("table", name="Metadata preview")
    expect(table).to_contain_text("LOCG (cached)")
    expect(table).to_contain_text(expected)
    page.get_by_role("button", name="Apply 1 missing value", exact=True).click()
    expect(tool).to_contain_text("Filled 1 missing value")
    page.reload()
    expect(tool).to_contain_text("0 suggested values")

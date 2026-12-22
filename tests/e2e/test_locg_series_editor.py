"""One series lookup feeds the standard Series editor, without a catalog walk."""

from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import locg_links
from pullbox.database import get_session_factory
from pullbox.models import Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.providers.metadata.locg import LocgDiscovery, SeriesHit, SeriesPage


@pytest.mark.e2e
@pytest.mark.usefixtures("sync_disabled")
def test_series_overview_inherits_only_missing_issue_labels(
    authed_page, seeded_server, monkeypatch
):
    from pullbox.models import Issue
    from pullbox.providers.metadata.locg import SeriesOverview

    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(title="Red Roots", sort_title="Red Roots", year_start=2026)
            db.add(series)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace="locg",
                    external_id="205125",
                    resource_url="https://leagueofcomicgeeks.com/comics/series/205125/red-roots",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
            issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
            db.add(issue)
            await db.flush()
            return series.id, issue.id

    sid, iid = seeded_server.run_on_server(seed())
    reader = AsyncMock()
    reader.series_details.return_value = SeriesHit(
        id=205125,
        title="Red Roots",
        slug="red-roots",
        overview=SeriesOverview(genres="Crime\nMystery", keywords="Pixel Age"),
    )
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/{sid}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit series metadata")
    dialog.get_by_role("button", name="Fetch provider values").click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    for key, value in [("Genres", "Crime"), ("Keywords", "Pixel Age")]:
        dialog.get_by_role("button", name=f"Compare {key} sources").click()
        dialog.get_by_role("menuitem", name=f"LOCG: {value}", exact=False).click()
    with page.expect_response("**/metadata-editor/write") as saved:
        dialog.get_by_role("button", name="Save changes").click()
    assert saved.value.ok, saved.value.text()
    page.goto(f"{seeded_server}/issues/{iid}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    genres = dialog.get_by_label("New Genres", exact=True)
    expect(genres).to_contain_text("Add genre")
    inherited = dialog.get_by_text("Inherited from series: Crime, Mystery", exact=True)
    expect(inherited).to_be_visible()
    genres.click()
    page.get_by_role("option", name="Horror", exact=True).click()
    expect(inherited).not_to_be_visible()
    keywords = dialog.get_by_text("Inherited from series: Pixel Age", exact=True)
    expect(keywords).to_be_visible()
    dialog.get_by_role("button", name="Protect Keywords from refresh").click()
    expect(keywords).not_to_be_visible()
    reader.series_details.assert_awaited_once_with(205125, "red-roots")
    reader.issue_details.assert_not_awaited()


@pytest.mark.e2e
@pytest.mark.usefixtures("sync_disabled")
def test_verified_series_values_survive_save_and_reopen(authed_page, seeded_server, monkeypatch):
    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(title="Barbara Gordon", sort_title="barbara gordon", year_start=2025)
            db.add(series)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace="locg",
                    external_id=str(198526 + series.id),
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
            return series.id

    sid = seeded_server.run_on_server(seed())
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(
        items=(
            SeriesHit(id=198526 + sid, title="Barbara Gordon: Breakout", publisher="DC", year=2026),
        ),
        total=1,
    )
    discovery = LocgDiscovery(reader)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    page.goto(f"{seeded_server}/series/{sid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit series metadata", exact=True)
    fetch = dialog.get_by_role("button", name="Fetch provider values")
    expect(fetch).to_be_enabled()
    assert not reader.mock_calls
    fetch.click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    expect(dialog.get_by_role("button", name="Refresh LOCG")).to_have_count(0)
    for label, value in (
        ("Title", "Barbara Gordon: Breakout"),
        ("Publisher", "DC"),
        ("Start year", "2026"),
    ):
        field = dialog.get_by_role("group", name=label, exact=True)
        field.get_by_role("button", name=f"Compare {label} sources").click()
        field.get_by_role("menuitem", name=f"LOCG: {value}", exact=True).click()
        expect(field.get_by_text("Selected source: LOCG")).to_be_visible()
    with page.expect_response("**/metadata-editor/write") as saved:
        dialog.get_by_role("button", name="Save changes").click()
    assert saved.value.ok, saved.value.text()
    page.reload()
    edit.click()
    expect(dialog.get_by_text("Saved source: LOCG", exact=True)).to_have_count(3)
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Barbara Gordon: Breakout")
    expect(dialog.get_by_text("LOCG: Checked", exact=False)).to_be_visible()
    reader.series.assert_awaited_once_with("Barbara Gordon")
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_not_awaited()

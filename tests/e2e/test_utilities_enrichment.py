"""One selected series: review, fill missing library values, verify on reload."""

import asyncio
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect
from sqlalchemy import func, select

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.metadata_sources import MetadataFetch, ProviderIssueRead, SourceStatus
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.utilities import UtilitiesPage

pytestmark = pytest.mark.e2e


@contextmanager
def _slow_settle(page):
    """Expose controls that paint before HTMX binds their first activation."""
    previous = page.evaluate("htmx.config.defaultSettleDelay")
    page.evaluate("htmx.config.defaultSettleDelay = 30000")
    try:
        yield
    finally:
        page.evaluate("delay => { htmx.config.defaultSettleDelay = delay; }", previous)


async def _seed(browser: str, *, linked: bool = True) -> tuple[str, int, int]:
    async with get_session_factory().begin() as session:
        series = Series(title=f"Example & Friends {browser}", sort_title="Example", year_start=2009)
        session.add(series)
        await session.flush()
        issue = Issue(series_id=series.id, issue_number=1)
        session.add(issue)
        await session.flush()
        verified = dict(
            identity_namespace=IdentityNamespace.COMICVINE,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
        )
        session.add(
            SeriesExternalIdentity(
                series_id=series.id, external_id=str(4000 + series.id), **verified
            )
        )
        if linked:
            session.add(
                IssueExternalIdentity(
                    issue_id=issue.id, external_id=str(5000 + issue.id), **verified
                )
            )
        return str(4000 + series.id), series.id, issue.id


def test_review_link_opens_local_picker_without_starting_a_search(
    authed_page, seeded_server, monkeypatch
):
    async def no_series(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    monkeypatch.setattr(ComicVineLocalSource, "series", no_series)
    _, sid, iid = seeded_server.run_on_server(_seed("Link review", linked=False))
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}")
    action = page.get_by_role("link", name="Review ComicVine Local for #1")
    expect(action).to_be_visible()
    for link in (action, page.get_by_role("link", name="Preview again")):
        assert link.evaluate("el => el.getBoundingClientRect().height") >= 32
    assert_no_axe_violations(page, name="enrichment-link-review", include=["#enrichment"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    requests = []

    def record_post(request):
        if request.method == "POST":
            requests.append(request.url)

    page.context.on("request", record_post)
    with page.expect_popup() as opened:
        action.click()
    detail = opened.value
    try:
        dialog = detail.get_by_role("dialog", name="Link issue metadata provider")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("Provider", exact=True)).to_contain_text("ComicVine Local")
        expect(dialog.get_by_role("button", name="Browse provider issues")).to_be_enabled()
        expect(detail).to_have_url(f"{seeded_server}/issues/{iid}")
        assert not any("/metadata-links/" in url for url in requests)
        detail.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        detail.reload()
        expect(detail.get_by_role("button", name="Link provider", exact=True)).to_be_enabled()
        expect(dialog).to_be_hidden()
    finally:
        page.context.remove_listener("request", record_post)
        detail.close()
    expect(action).to_be_visible()


def test_review_series_link_and_stale_issue_link(authed_page, seeded_server, browser_name):
    async def unlinked_series():
        async with get_session_factory().begin() as db:
            series = Series(title="Review parent", sort_title="Review parent")
            db.add(series)
            await db.flush()
            return series.id

    page = authed_page
    sid = seeded_server.run_on_server(unlinked_series())
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}")
    with page.expect_popup() as opened:
        page.get_by_role("link", name="Review ComicVine Local for Series").click()
    detail = opened.value
    try:
        dialog = detail.get_by_role("dialog", name="Link metadata provider", exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("Series title", exact=True)).to_have_value("Review parent")
        expect(dialog.get_by_label("Provider", exact=True)).to_contain_text("ComicVine Local")
    finally:
        detail.close()

    _, _, issue_id = seeded_server.run_on_server(_seed("Stale link " + browser_name))
    page.goto(f"{seeded_server}/issues/{issue_id}#link-provider=comicvine_local")
    card = page.get_by_test_id("issue-metadata-links")
    expect(card.get_by_role("alert")).to_contain_text("already linked or no longer available")
    expect(page.get_by_role("dialog", name="Link issue metadata provider")).to_be_hidden()


def test_field_groups_replace_stale_preview_before_apply(
    authed_page, seeded_server, browser_name, monkeypatch
):
    parent, sid, iid = seeded_server.run_on_server(_seed(f"Field groups {browser_name}"))

    async def mark_owned():
        async with get_session_factory().begin() as db:
            (await db.get(Issue, iid)).status = IssueStatus.OWNED

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                title="Not selected",
                page_count=32,
            ),
        )

    seeded_server.run_on_server(mark_owned())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}&owned_only=true")
    missing = page.get_by_role("radio", name="Missing values only")
    managed = page.get_by_role("radio", name="Refresh existing metadata")
    expect(missing).to_be_checked()
    original = page.get_by_role("button", name="Apply 2 missing values")
    expect(original).to_be_visible()
    managed.check()
    expect(original).to_be_hidden()
    page.get_by_role("button", name="Update preview").click()
    expect(page.get_by_role("columnheader", name="Current value")).to_be_visible()
    expect(managed).to_be_checked()
    missing.check()
    page.get_by_role("button", name="Update preview").click()
    expect(original).to_be_visible()
    picker = page.locator("#enrichment summary", has_text="Field groups")
    expect(picker).to_be_visible()
    picker.click()
    page.get_by_role("button", name="Clear all", exact=True).click()
    expect(original).to_be_hidden()
    update = page.get_by_role("button", name="Update preview")
    expect(update).to_be_disabled()
    pages = page.get_by_role("checkbox", name="Catalog page count", exact=True)
    pages.check()
    expect(update).to_be_enabled()
    assert_no_axe_violations(page, name="enrichment-field-groups", include=["#enrichment"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    update.click()
    table = page.get_by_role("table", name="Metadata preview")
    expect(table).to_contain_text("32")
    expect(table).not_to_contain_text("Not selected")
    expect(picker).to_contain_text("Catalog page count")
    page.get_by_role("button", name="Apply 1 missing value", exact=True).click()
    expect(page.locator("#enrichment")).to_contain_text("Filled 1 missing value")

    async def check_issue():
        async with get_session_factory()() as db:
            issue = await db.get(Issue, iid)
            assert issue.page_count == 32 and issue.title is None

    seeded_server.run_on_server(check_issue())
    picker.click()
    expect(pages).to_be_checked()
    expect(page.get_by_role("checkbox", name="Creator credits")).not_to_be_checked()


def test_cached_details_require_explicit_preview_and_keep_scope(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from pullbox.config import get_settings
    from pullbox.schemas.metadata_sources import SourceCapability
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import read_source_policies

    name = f"Cached details {browser_name}"
    parent, sid, iid = seeded_server.run_on_server(_seed(name))
    settings = get_settings().model_copy(update={"comicvine_api_key": "unused"})
    monkeypatch.setattr("pullbox.services.metadata_sources.get_settings", lambda: settings)

    async def populate():
        factory = get_session_factory()
        source = MetadataSource.COMICVINE_API
        async with factory() as db:
            policy = next(p for p in await read_source_policies(db) if p.source == source)
            assert policy.enabled and policy.credential_configured

        async def load(validator):
            return MetadataFetch(
                status=SourceStatus.OK,
                data=ProviderIssueRead(
                    source=source,
                    identity_namespace=source.identity_namespace,
                    external_id=str(5000 + iid),
                    series_external_id=parent,
                    issue_number_text="1",
                    page_count=48,
                    list_choices={"characters": ("Jo", "Sam"), "locations": ("Mars",)},
                    resource_ids={"characters": ("8", "9")},
                ),
            )

        await MetadataReadCache(factory).get(
            source,
            policy.revision,
            SourceCapability.ISSUE_DETAILS,
            str(5000 + iid),
            1,
            MetadataFetch[ProviderIssueRead],
            load,
            lambda _: None,
            conditional=False,
        )

    async def missing(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    seeded_server.run_on_server(populate())
    monkeypatch.setattr(ComicVineLocalSource, "issue", missing)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}&groups=pages")
    expect(page.locator("#enrichment")).to_contain_text("0 suggested values")
    picker = page.get_by_label("Local catalog", exact=True)
    picker.click()
    option = page.get_by_role("option", name="Local catalogs + cached API results")
    expect(option).to_be_visible()
    option.click()
    expect(page.get_by_role("button", name="Update preview")).to_be_visible()
    page.get_by_role("button", name="Update preview").click()
    expect(page.get_by_role("table", name="Metadata preview")).to_contain_text(
        "ComicVine API (cached)"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-cached", include=["#enrichment"])
    page.get_by_role("button", name="Apply 1 missing value", exact=True).click()
    expect(page.locator("#enrichment")).to_contain_text("Filled 1 missing value")
    expect(picker).to_contain_text("Local catalogs + cached API results")
    page.locator("#enrichment summary", has_text="Field groups").click()
    page.get_by_role("button", name="Clear all", exact=True).click()
    page.get_by_role("checkbox", name="Appearances", exact=True).check()
    expect(
        page.get_by_text("Characters, Teams, Locations and Universes", exact=False)
    ).to_be_visible()
    page.get_by_role("button", name="Update preview").click()
    table = page.get_by_role("table", name="Metadata preview")
    expect(table).to_contain_text("Jo; Sam")
    expect(table).to_contain_text("Mars")
    expect(table).to_contain_text("ComicVine API (cached)")
    page.get_by_role("button", name="Apply 2 missing values", exact=True).click()
    expect(page.locator("#enrichment")).to_contain_text("Filled 2 missing values")
    page.reload()
    expect(page.locator("#enrichment")).to_contain_text("0 suggested values")


def test_selected_online_lookup_requires_consent_and_does_not_repeat(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.config import get_settings

    name = f"Online gaps {browser_name}"
    parent, _, iid = seeded_server.run_on_server(_seed(name))
    settings = get_settings().model_copy(update={"comicvine_api_key": "unused"})
    monkeypatch.setattr("pullbox.services.metadata_sources.get_settings", lambda: settings)
    monkeypatch.setattr(
        "pullbox.services.metadata_sources.get_comicvine_api_key", AsyncMock(return_value="unused")
    )
    adapter = AsyncMock(issue=AsyncMock())
    adapter.issue.return_value = MetadataFetch(
        status=SourceStatus.OK,
        data=ProviderIssueRead(
            source=MetadataSource.COMICVINE_API,
            identity_namespace=IdentityNamespace.COMICVINE,
            external_id=str(5000 + iid),
            series_external_id=parent,
            issue_number_text="1",
            page_count=72,
        ),
    )
    monkeypatch.setattr("pullbox.providers.metadata.sources._api", lambda runtime: adapter)

    async def missing(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    monkeypatch.setattr(ComicVineLocalSource, "issue", missing)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?q={name}&groups=pages")
    page.get_by_role("button", name="Choose issues").click()
    page.get_by_role("checkbox", name="#1 ").first.check()
    online = page.get_by_label("Online lookup", exact=True)
    expect(online).not_to_be_visible()
    catalog = page.get_by_label("Local catalog", exact=True)
    catalog.click()
    page.get_by_role("option", name="Local catalogs + cached API results").click()
    expect(online).to_contain_text("Off")
    online.click()
    page.get_by_role("option", name="ComicVine API").click()
    expect(page.get_by_role("button", name="Preview with ComicVine API")).to_be_visible()
    catalog.click()
    page.get_by_role("option", name="Both local catalogs").click()
    expect(online).not_to_be_visible()
    catalog.click()
    page.get_by_role("option", name="Local catalogs + cached API results").click()
    expect(online).to_contain_text("Off")
    online.click()
    page.get_by_role("option", name="ComicVine API").click()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-online", include=["#enrichment"])
    adapter.issue.assert_not_awaited()
    page.get_by_role("button", name="Preview with ComicVine API").click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("Online lookup: ComicVine API")
    expect(job).to_contain_text("1 suggested value")
    expect(job.get_by_role("table")).to_contain_text("72")
    page.get_by_role("button", name="Preview again").click()
    expect(job).not_to_contain_text("Online lookup:")
    expect(job).to_contain_text("1 suggested value")
    page.get_by_role("button", name="Apply 1 missing value across selected issues").click()
    expect(job).to_contain_text("Filled 1 missing value")
    adapter.issue.assert_awaited_once()


def test_deferred_lookup_reopens_only_after_operator_retry(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from pullbox.config import get_settings
    from pullbox.models.metadata_source_account import MetadataSourceAccount
    from pullbox.services.metadata_discovery import MetadataSourceError

    name = f"Deferred lookup {browser_name}"
    parent, _, iid = seeded_server.run_on_server(_seed(name))
    settings = get_settings().model_copy(update={"comicvine_api_key": "unused"})
    monkeypatch.setattr("pullbox.services.metadata_sources.get_settings", lambda: settings)
    monkeypatch.setattr(
        "pullbox.services.metadata_sources.get_comicvine_api_key", AsyncMock(return_value="unused")
    )
    adapter = AsyncMock(issue=AsyncMock())
    adapter.issue.side_effect = [
        MetadataSourceError(SourceStatus.RATE_LIMITED),
        MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_API,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=str(5000 + iid),
                series_external_id=parent,
                issue_number_text="1",
                page_count=37,
            ),
        ),
    ]
    monkeypatch.setattr("pullbox.providers.metadata.sources._api", lambda runtime: adapter)

    async def missing(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    async def expire_hold():
        async with get_session_factory().begin() as db:
            account = await db.scalar(
                select(MetadataSourceAccount).where(
                    MetadataSourceAccount.source == MetadataSource.COMICVINE_API.value
                )
            )
            account.retry_at = datetime.now(UTC) - timedelta(seconds=1)

    monkeypatch.setattr(ComicVineLocalSource, "issue", missing)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(
        f"{seeded_server}/utilities/enrich-metadata?q={name}&groups=pages&catalog=local_cached"
    )
    page.get_by_role("button", name="Choose issues").click()
    page.get_by_role("checkbox", name="#1 ").first.check()
    page.get_by_label("Online lookup", exact=True).click()
    page.get_by_role("option", name="ComicVine API").click()
    page.get_by_role("button", name="Preview with ComicVine API").click()
    job = page.locator("#enrichment-job")
    page.get_by_role("link", name="Deferred 1").click()
    check = page.get_by_role("link", name="Check availability")
    expect(check).to_be_visible()
    expect(job).to_contain_text("No automatic retries")
    assert_no_axe_violations(page, name="enrichment-deferred", include=["#enrichment-job"])
    seeded_server.run_on_server(expire_hold())
    retry = page.get_by_role("button", name="Retry 1 ComicVine API lookup", exact=True)
    with _slow_settle(page):
        check.click()
        expect(retry).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    adapter.issue.assert_awaited_once()
    with page.expect_request("**/retry-deferred") as sent:
        retry.click()
    assert sent.value.resource_type == "xhr"
    assert bool(sent.value.headers.get("x-csrf-token"))
    expect(job).to_contain_text("1 suggested value")
    expect(job.get_by_role("table")).to_contain_text("37")
    assert adapter.issue.await_count == 2


def test_catalog_filter_changes_require_a_new_preview(authed_page, seeded_server, monkeypatch):
    parent, sid, _ = seeded_server.run_on_server(_seed("Catalog choice"))

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                page_count=34,
            ),
        )

    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?series_id={sid}&groups=pages")
    apply = page.get_by_role("button", name="Apply 1 missing value", exact=True)
    expect(apply).to_be_visible()
    catalog = page.get_by_label("Local catalog", exact=True)
    expect(catalog).to_contain_text("Both local catalogs")
    catalog.click()
    page.get_by_role("option", name="GCD Local only").click()
    expect(apply).to_be_hidden()
    update = page.get_by_role("button", name="Update preview")
    update.click()
    expect(page.locator("#enrichment")).to_contain_text("0 suggested values")
    expect(catalog).to_contain_text("GCD Local only")
    catalog.click()
    page.get_by_role("option", name="Comic Vine Local only").click()
    page.locator("#enrichment summary", has_text="Field groups").click()
    page.get_by_role("checkbox", name="Content rating").check()
    page.get_by_role("checkbox", name="Catalog page count").uncheck()
    expect(update).to_be_disabled()
    expect(page.get_by_text("Content rating requires GCD Local.", exact=False)).to_be_visible()
    page.get_by_role("checkbox", name="Catalog page count").check()
    expect(update).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-catalog-choice", include=["#enrichment"])
    update.click()
    expect(apply).to_be_visible()
    apply.click()
    expect(page.locator("#enrichment")).to_contain_text("Filled 1 missing value")
    expect(catalog).to_contain_text("Comic Vine Local only")


def test_field_groups_follow_scope_search_and_whole_series(
    authed_page, seeded_server, browser_name, monkeypatch
):
    name = f"Filtered job {browser_name}"
    seeded_server.run_on_server(_seed(name))

    async def missing(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    monkeypatch.setattr(ComicVineLocalSource, "issue", missing)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata?owned_only=true")
    catalog = page.get_by_label("Local catalog", exact=True)
    expect(catalog).to_be_visible()
    catalog.click()
    page.get_by_role("option", name="Comic Vine Local only").click()
    picker = page.locator("#enrichment summary", has_text="Field groups")
    picker.click()
    page.get_by_role("button", name="Clear all", exact=True).click()
    page.get_by_role("checkbox", name="Creator credits").check()
    page.get_by_role("link", name="Series and all issues", exact=True).click()
    expect(picker).to_contain_text("Creator credits")
    expect(catalog).to_contain_text("Comic Vine Local only")
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    expect(picker).to_contain_text("Creator credits")
    picker.click()
    page.get_by_role("checkbox", name="Catalog page count").check()
    page.get_by_role("button", name="Preview whole series", exact=True).click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("1 of 1 records processed")
    expect(job).to_contain_text("Field groups: Catalog page count, Creator credits")
    expect(job).to_contain_text("Comic Vine Local only")
    first = page.url
    page.get_by_role("button", name="Preview again", exact=True).click()
    expect(page).not_to_have_url(first)
    expect(job).to_contain_text("Comic Vine Local only")
    expect(job).to_contain_text("Field groups: Catalog page count, Creator credits")


@pytest.mark.parametrize("mode", ["page", "job"])
def test_owned_only_review_by_page_and_background_job(
    authed_page, seeded_server, browser_name, monkeypatch, mode
):
    name = f"Owned subset {mode} {browser_name}"
    parent, sid, iid = seeded_server.run_on_server(_seed(name))

    async def mark_owned():
        async with get_session_factory().begin() as db:
            (await db.get(Issue, iid)).status = IssueStatus.OWNED
            db.add(Issue(series_id=sid, issue_number=2, status=IssueStatus.WANTED))

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                title="Only this issue",
            ),
        )

    seeded_server.run_on_server(mark_owned())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    scope = page.get_by_role("link", name="Owned issues only", exact=True)
    scope.click()
    expect(scope).to_have_attribute("aria-current", "page")
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page.get_by_text("1 of 2 owned", exact=False)).to_be_visible()
    page.get_by_role("link", name=f"Preview by page: Example & Friends {name}").click()
    expect(page.get_by_role("table", name="Metadata preview")).to_contain_text("Only this issue")
    expect(page.get_by_text("Review provider links", exact=False)).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="owned-enrichment-preview", include=["#enrichment"])
    if mode == "page":
        page.get_by_role("button", name="Apply 1 missing value", exact=True).click()
        expect(page.locator("#enrichment")).to_contain_text("Filled 1 missing value")
        expect(scope).to_have_attribute("aria-current", "page")
        page.reload()
        expect(page.locator("#enrichment")).to_contain_text("0 suggested values for 1 owned issue")
        return
    page.get_by_role("link", name="Change series").click()
    page.get_by_role("button", name="Preview all owned issues", exact=True).click()
    expect(page.get_by_role("table", name="Metadata preview")).to_contain_text("Only this issue")
    expect(page.locator("#enrichment-job")).to_contain_text("1 of 1 records processed")
    page.get_by_role("button", name="Apply 1 missing value across owned issues").click()
    expect(page.locator("#enrichment-job")).to_contain_text("Filled 1 missing value")
    page.get_by_role("button", name="Preview again").click()
    expect(page.locator("#enrichment-job")).to_contain_text("0 suggested values")
    expect(page.locator("#enrichment-job")).to_contain_text("1 of 1 records processed")


def test_preview_selected_series(authed_page, seeded_server, browser_name, monkeypatch):
    parent, _, _ = seeded_server.run_on_server(_seed(browser_name))
    release = threading.Event()

    async def fetch_series(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    async def fetch_issue(self, identifier, *, validator=None):
        await asyncio.to_thread(release.wait, 8)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                title="First meeting",
                page_count=32,
            ),
        )

    monkeypatch.setattr(ComicVineLocalSource, "series", fetch_series)
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    UtilitiesPage(page, seeded_server).goto()
    page.get_by_test_id("utilities-overview-card-enrich-metadata").click()
    # The module's shared library can have more than one page of Example & Friends.
    query = f"Example & Friends {browser_name}"
    page.get_by_label("Series title", exact=True).fill(query)
    page.get_by_role("button", name="Search", exact=True).click()
    try:
        page.get_by_role("link", name=f"Preview by page: {query}").focus()
        page.keyboard.press("Enter")
        expect(page.get_by_test_id("enrich-loading")).to_be_visible()
    finally:
        release.set()
    table = page.get_by_role("table", name="Metadata preview")
    expect(table).to_contain_text("First meeting")
    expect(table).to_contain_text("ComicVine Local")
    expect(page.get_by_test_id("utilities-enrichment-page")).to_contain_text("2 suggested values")
    apply = page.get_by_role("button", name="Apply 2 missing values")
    expect(apply).to_be_enabled()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    apply.click()
    expect(page.get_by_test_id("utilities-enrichment-page")).to_contain_text(
        "Filled 2 missing values"
    )
    expect(apply).to_have_count(0)
    page.reload()
    expect(page.get_by_test_id("utilities-enrichment-page")).to_contain_text("0 suggested values")
    expect(apply).to_have_count(0)
    page.get_by_role("link", name="Change series").click()
    expect(page.get_by_label("Series title", exact=True)).to_have_value(query)
    expect(table).to_have_count(0)


def test_work_estimate_updates_before_queuing(authed_page, seeded_server, browser_name):
    name = f"Estimate {browser_name}"
    _, sid, iid = seeded_server.run_on_server(_seed(name))

    async def populate():
        async with get_session_factory().begin() as db:
            (await db.get(Issue, iid)).status = IssueStatus.OWNED
            db.add_all(Issue(series_id=sid, issue_number=i) for i in range(2, 26))

    seeded_server.run_on_server(populate())
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    requests = []

    def record_request(request):
        if request.method == "POST" and "/enrich-metadata" in request.url:
            requests.append(request.url)

    page.on("request", record_request)
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    estimate = page.get_by_test_id("enrichment-work-estimate")
    expect(estimate).to_contain_text("Records to check: 26")
    expect(estimate).to_contain_text("Review pages: 2")
    expect(estimate).to_contain_text("Linked issues: 1 of 25")
    page.locator("#enrichment summary", has_text="Field groups").click()
    page.get_by_role("button", name="Clear all", exact=True).click()
    expect(estimate).to_be_hidden()
    page.get_by_role("checkbox", name="Creator credits").check()
    expect(estimate).to_contain_text("Records to check: 25")
    expect(estimate).to_contain_text("Review pages: 1")
    catalog = page.get_by_label("Local catalog", exact=True)
    catalog.click()
    page.get_by_role("option", name="GCD Local only").click()
    expect(estimate).to_contain_text("Linked issues: 0 of 25")
    catalog.click()
    page.get_by_role("option", name="Both local catalogs").click()
    page.get_by_role("checkbox", name="Titles and summaries").check()
    expect(estimate).to_contain_text("Records to check: 26")
    page.get_by_role("link", name="Owned issues only", exact=True).click()
    expect(estimate).to_contain_text("Records to check: 1")
    expect(estimate).to_contain_text("Linked issues: 1 of 1")
    estimate.scroll_into_view_if_needed()
    expect(estimate).to_be_in_viewport()
    assert not requests
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-work-estimate", include=["#enrichment"])


def test_selected_issues_persist_across_pages_and_search(
    authed_page, seeded_server, browser_name, monkeypatch
):
    name = f"Selection {browser_name}"
    parent, sid, _ = seeded_server.run_on_server(_seed(name))

    async def populate():
        async with get_session_factory().begin() as db:
            db.add_all(Issue(series_id=sid, issue_number=i) for i in range(2, 27))

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                title="Only this issue",
            ),
        )

    seeded_server.run_on_server(populate())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    choose = page.get_by_role("button", name="Choose issues")
    expect(choose).to_be_visible()
    choose.click()
    preview = page.get_by_role("button", name="Preview selected issues")
    expect(preview).to_be_disabled()
    expect(page.get_by_role("button", name="Preview whole series")).not_to_be_visible()
    first = page.get_by_role("checkbox", name="#1 ", exact=False).first
    first.check()
    page.get_by_role("button", name="Next issues").click()
    page.get_by_role("checkbox", name="#26 ").check()
    page.get_by_label("Issue number or title").fill("#1")
    page.get_by_role("button", name="Find issues").click()
    expect(first).to_be_checked()
    expect(page.get_by_text("2 selected", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-selected-issues", include=["#enrichment"])
    preview.click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("2 of 2 records processed")
    expect(job).to_contain_text("Only this issue")
    page.get_by_role("button", name="Apply 1 missing value across selected issues").click()
    expect(job).to_contain_text("Filled 1 missing value")
    page.get_by_role("button", name="Preview again").click()
    expect(job).to_contain_text("2 of 2 records processed")
    expect(job).to_contain_text("0 suggested values")


def test_publisher_enrichment_keeps_the_scope_and_filters(
    authed_page, seeded_server, browser_name, monkeypatch
):
    name = f"Sample Press {browser_name}"
    parent, sid, iid = seeded_server.run_on_server(_seed(name))

    async def populate():
        async with get_session_factory().begin() as db:
            publisher = Publisher(name=name)
            db.add(publisher)
            await db.flush()
            (await db.get(Series, sid)).publisher_id = publisher.id
            (await db.get(Issue, iid)).status = IssueStatus.OWNED
            sibling = Series(
                title="Other title", sort_title="Other title", publisher_id=publisher.id
            )
            db.add(sibling)
            await db.flush()
            db.add_all(Issue(series_id=sibling.id, issue_number=i) for i in range(1, 26))

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                page_count=36,
            ),
        )

    seeded_server.run_on_server(populate())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    publishers = page.get_by_role("link", name="Publishers", exact=True)
    expect(publishers).to_be_visible()
    publishers.click()
    page.get_by_label("Publisher name", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    estimate = page.get_by_test_id("enrichment-work-estimate")
    expect(estimate).to_contain_text("Records to check: 28")
    expect(estimate).to_contain_text("Review pages: 2")
    expect(estimate).to_contain_text("Linked issues: 1 of 26")
    page.locator("#enrichment summary", has_text="Field groups").click()
    page.get_by_role("button", name="Clear all", exact=True).click()
    page.get_by_role("checkbox", name="Catalog page count").check()
    expect(estimate).to_contain_text("Records to check: 26")
    page.get_by_role("link", name="Owned issues only", exact=True).click()
    expect(estimate).to_contain_text("Records to check: 1")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-publisher", include=["#enrichment"])
    page.get_by_role("button", name="Preview publisher", exact=True).click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("1 of 1 records processed")
    expect(job).to_contain_text("Owned issues only")
    expect(job).to_contain_text("Example & Friends " + name)
    page.get_by_role("button", name="Apply 1 missing value for this publisher").click()
    expect(job).to_contain_text("Filled 1 missing value")
    page.get_by_role("button", name="Preview again").click()
    expect(job).to_contain_text("0 suggested values")
    expect(job).to_contain_text("1 of 1 records processed")


def test_entire_library_owned_preview_and_apply(
    authed_page, seeded_server, browser_name, monkeypatch
):
    name = f"No publisher {browser_name}"
    parent, _, iid = seeded_server.run_on_server(_seed(name))

    async def populate():
        async with get_session_factory().begin() as db:
            (await db.get(Issue, iid)).status = IssueStatus.OWNED
            await db.flush()
            return await db.scalar(
                select(func.count(Issue.id)).where(Issue.status == IssueStatus.OWNED)
            )

    async def fetch_issue(self, identifier, *, validator=None):
        if identifier != str(5000 + iid):
            return MetadataFetch(status=SourceStatus.NOT_FOUND)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                page_count=43,
            ),
        )

    owned = seeded_server.run_on_server(populate())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(
        f"{seeded_server}/utilities/enrich-metadata?by=publisher&q=Sample&groups=pages&catalog=comicvine_local"
    )
    library = page.get_by_role("link", name="Entire library", exact=True)
    expect(library).to_be_visible()
    library.click()
    expect(page.get_by_role("searchbox", name="Publisher name")).to_have_count(0)
    expect(page.get_by_role("searchbox", name="Series title")).to_have_count(0)
    page.get_by_role("link", name="Owned issues only", exact=True).click()
    expect(page.get_by_test_id("enrichment-work-estimate")).to_contain_text(
        f"Records to check: {owned}"
    )
    expect(page.get_by_role("button", name="Preview publisher")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-entire-library", include=["#enrichment"])
    page.get_by_role("button", name="Preview library", exact=True).click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text(f"{owned} of {owned} records processed")
    expect(job).to_contain_text("Owned issues only")
    expect(job).to_contain_text("Comic Vine Local only")
    expect(job).to_contain_text("Field groups: Catalog page count")
    expect(job).to_contain_text("Example & Friends " + name)
    page.get_by_role("button", name="Apply 1 missing value across the library").click()
    expect(job).to_contain_text("Filled 1 missing value")
    original = page.url
    job.get_by_role("button", name="Review conflicts on 1 updated record").click()
    conflicts = page.locator("#metadata-conflicts")
    expect(conflicts).to_contain_text("1 of 1 records checked")
    expect(conflicts).to_contain_text("No managed comic to compare.")
    page.goto(original)
    page.get_by_role("button", name="Preview again").click()
    expect(job).to_contain_text("0 suggested values")
    expect(job).to_contain_text(f"{owned} of {owned} records processed")
    page.get_by_role("link", name="Refresh library metadata", exact=True).click()
    expect(page.get_by_role("button", name="Preview library", exact=True)).to_be_visible()
    expect(page.get_by_test_id("enrichment-work-estimate")).to_contain_text(
        f"Records to check: {owned}"
    )


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_result_filters_review_saved_run_without_repeating_preview(
    authed_page, seeded_server, browser_name, monkeypatch, theme
):
    name = f"Filters {browser_name} {theme}"
    parent, sid, iid = seeded_server.run_on_server(_seed(name))

    async def populate():
        async with get_session_factory().begin() as db:
            db.add_all(Issue(series_id=sid, issue_number=i) for i in range(2, 28))

    async def fetch_issue(self, identifier, *, validator=None):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                page_count=32,
            ),
        )

    seeded_server.run_on_server(populate())
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.add_init_script(f"localStorage.setItem('pullbox-theme', '{theme}')")
    page.goto(f"{seeded_server}/utilities/enrich-metadata?q={name}&groups=pages")
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    page.get_by_role("button", name="Preview whole series", exact=True).click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("27 of 27 records processed")
    filters = job.get_by_role("navigation", name="Result filters")
    expect(filters.get_by_role("link", name="Suggestions 1", exact=True)).to_be_visible()
    posts = []

    def record_post(request):
        if request.method == "POST" and "/utilities/enrich-metadata" in request.url:
            posts.append(request.url)

    page.on("request", record_post)
    filters.get_by_role("link", name="Review links 26", exact=True).click()
    expect(job.get_by_role("link", name="Review ComicVine Local for #2 (")).to_be_visible()
    expect(job.get_by_role("table")).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    job.get_by_role("button", name="Next").click()
    expect(job.get_by_role("link", name="Review ComicVine Local for #27 (")).to_be_visible()
    assert "result=links" in page.url and "page=2" in page.url
    page.reload()
    expect(filters.locator('[aria-current="page"]')).to_contain_text("Review links")
    expect(job.get_by_role("link", name="Review ComicVine Local for #27 (")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-result-filters", include=["#enrichment-job"])
    job.get_by_role("link", name="Review all suggestions").click()
    expect(job.get_by_role("table", name="Metadata preview")).to_contain_text("Catalog page count")
    assert "result=suggestions" in page.url and "page=" not in page.url and not posts
    results = page.url
    record = job.get_by_role("link", name="Open issue #1 (opens in a new tab)", exact=True)
    expect(record).to_have_attribute("rel", "noopener")
    expect(record).to_have_attribute("hx-boost", "false")
    assert_no_axe_violations(page, name="enrichment-record-links", include=["#enrichment-job"])
    with page.expect_popup() as opened:
        record.focus()
        record.press("Enter")
    detail = opened.value
    try:
        expect(detail).to_have_url(f"{seeded_server}/issues/{iid}")
        expect(detail.get_by_test_id("issue-metadata-links")).to_be_visible()
    finally:
        detail.close()
    expect(page).to_have_url(results)
    assert not posts
    job.get_by_role("button", name="Apply 1 missing value across series").click()
    expect(filters.get_by_role("link", name="Updated 1", exact=True)).to_be_visible()
    expect(job.get_by_role("table", name="Saved metadata")).to_contain_text("32")
    expect(record).to_have_attribute("href", f"/issues/{iid}")


def test_run_history_filters_and_reopens_saved_results(authed_page, seeded_server, browser_name):
    from pullbox.utilities.models import UtilityJob

    name = f"History {browser_name}"
    seeded_server.run_on_server(_seed(name, linked=False))
    page = authed_page
    base = f"{seeded_server}/utilities/enrich-metadata"
    page.goto(f"{base}?q={name}&groups=pages")
    page.get_by_role("button", name="Preview whole series", exact=True).click()
    job = page.locator("#enrichment-job")
    job.get_by_role("button", name="Recheck #1", exact=True).click()
    expect(job).to_contain_text("This issue only")
    expect(job).to_contain_text("Preview · Completed")
    saved = page.url

    async def newer_runs():
        async with get_session_factory().begin() as db:
            original = await db.get(UtilityJob, saved.rsplit("/", 1)[1])
            for i in range(8):
                db.add(
                    UtilityJob(
                        id=f"{browser_name}-later-{i}",
                        created_by=original.created_by,
                        job_type=original.job_type,
                        state=original.state,
                        config=original.config,
                        created_at=datetime.now(UTC).isoformat(),
                        total_items=1,
                        display_name=f"Later recheck {i}",
                    )
                )

    seeded_server.run_on_server(newer_runs())
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base)
    history = page.get_by_role("region", name="Refresh runs")
    expect(history).to_be_visible()
    posts = []
    page.on(
        "request",
        lambda req: (
            posts.append(req.url)
            if req.method == "POST" and "/enrich-metadata" in req.url
            else None
        ),
    )
    search = page.get_by_label("Series title", exact=True)
    search.fill("Keep my search")
    tab = history.get_by_role("link", name="Rechecks")
    with _slow_settle(page):
        tab.focus()
        tab.press("Enter")
        expect(history.locator('a[aria-current="page"]')).to_contain_text("Rechecks")
    expect(history).to_contain_text("Later recheck")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-run-history", include=["#enrichment-runs"])
    history.get_by_role("button", name="Next").click()
    link = history.get_by_role("link", name=f"Recheck metadata: Example & Friends {name} #1")
    expect(link).to_be_visible()
    expect(search).to_have_value("Keep my search")
    assert "runs=recheck" in page.url and "page=2" in page.url
    page.reload()
    link.click()
    expect(page).to_have_url(saved)
    expect(job).to_contain_text("This issue only")
    assert not posts


def test_page_recheck_returns_to_saved_match_results(authed_page, seeded_server, browser_name):
    name = f"Revisit page {browser_name}"
    _, sid, _ = seeded_server.run_on_server(_seed(name, linked=False))

    async def add_missing():
        async with get_session_factory().begin() as db:
            db.add_all(Issue(series_id=sid, issue_number=i) for i in (2, 3))

    seeded_server.run_on_server(add_missing())
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?q={name}&groups=pages")
    page.get_by_role("button", name="Preview whole series", exact=True).click()
    job = page.locator("#enrichment-job")
    unmatched = job.get_by_role("link", name="Unmatched 3", exact=True)
    expect(unmatched).to_be_visible()
    action = job.get_by_role("button", name="Recheck 3 records on this page", exact=True)
    with _slow_settle(page):
        unmatched.click()
        expect(action).to_be_visible()
    original = page.url
    expect(job.get_by_role("button", name="Recheck #2", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-recheck-page", include=["#enrichment-job"])
    action.focus()
    with page.expect_request("**/recheck?*") as sent:
        action.press("Enter")
    assert sent.value.resource_type == "xhr"
    assert bool(sent.value.headers.get("x-csrf-token"))
    expect(page).not_to_have_url(original)
    expect(job).to_contain_text("3 of 3 records processed")
    expect(job).to_contain_text("Rechecked records only")
    expect(job).not_to_contain_text("across the whole series")
    expect(job.get_by_role("button", name="Apply")).to_have_count(0)
    recheck_url = page.url
    page.get_by_role("link", name="Back to results").click()
    expect(page).to_have_url(original)
    expect(action).to_be_visible()
    expect(job.get_by_role("link", name="Unmatched 3", exact=True)).to_be_visible()
    expect(job.get_by_text("Last recheck: Unmatched.", exact=False)).to_have_count(3)
    last = job.get_by_role("link", name="View recheck for #2", exact=True)
    expect(last).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-latest-recheck", include=["#enrichment-job"])
    last.focus()
    last.press("Enter")
    expect(page).to_have_url(recheck_url)
    expect(job).to_contain_text("Rechecked records only")


def test_match_filters_open_the_affected_record_without_rechecking_the_catalog(
    authed_page, seeded_server, browser_name, monkeypatch
):
    name = f"Match review {browser_name}"
    parent, sid, iid = seeded_server.run_on_server(_seed(name))

    async def add_missing():
        async with get_session_factory().begin() as db:
            db.add(Issue(series_id=sid, issue_number=2))

    calls = []

    async def corrected_after_review(self, identifier, *, validator=None):
        calls.append(identifier)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="99" if len(calls) == 1 else "1",
                page_count=42,
            ),
        )

    seeded_server.run_on_server(add_missing())
    monkeypatch.setattr(ComicVineLocalSource, "issue", corrected_after_review)
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/utilities/enrich-metadata?q={name}&groups=pages")
    page.get_by_role("button", name="Preview whole series", exact=True).click()
    job = page.locator("#enrichment-job")
    expect(job).to_contain_text("2 of 2 records processed")
    job.get_by_role("link", name="Unmatched 1", exact=True).click()
    expect(job.get_by_role("link", name="Review ComicVine Local for #2")).to_be_visible()
    expect(job.get_by_role("button", name="Apply")).to_have_count(0)
    job.get_by_role("link", name="Check match 1", exact=True).click()
    action = job.get_by_role("link", name="Open issue #1")
    expect(action).to_be_visible()
    expect(job).to_contain_text("ComicVine Local lists #99. Your library has #1.")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-check-match", include=["#enrichment-job"])
    with page.expect_popup() as opened:
        action.focus()
        action.press("Enter")
    detail = opened.value
    try:
        expect(detail).to_have_url(f"{seeded_server}/issues/{iid}")
        expect(detail.get_by_test_id("issue-metadata-links")).to_be_visible()
        expect(detail.get_by_role("dialog", name="Link issue metadata provider")).to_be_hidden()
    finally:
        detail.close()
    expect(action).to_be_visible()
    assert len(calls) == 1
    original = page.url
    recheck = job.get_by_role("button", name="Recheck #1", exact=True)
    expect(recheck).to_be_visible()
    recheck.focus()
    recheck.press("Enter")
    expect(job).to_contain_text("1 of 1 records processed")
    expect(job.get_by_role("table", name="Metadata preview")).to_contain_text("42")
    expect(job).not_to_contain_text("across the whole series")
    expect(job.get_by_role("button", name="Apply 1 missing value to this issue")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(page, name="enrichment-recheck", include=["#enrichment-job"])
    recheck_url = page.url
    job.get_by_role("button", name="Preview again", exact=True).click()
    expect(page).not_to_have_url(recheck_url)
    expect(job).to_contain_text("1 of 1 records processed")
    latest = page.url
    job.get_by_role("button", name="Apply 1 missing value to this issue").click()
    expect(job).to_contain_text("Filled 1 missing value")
    page.get_by_role("link", name="Back to results").click()
    expect(page).to_have_url(original)
    expect(action).to_be_visible()
    expect(job).to_contain_text("ComicVine Local lists #99. Your library has #1.")
    expect(job).to_contain_text("Last recheck: 1 suggestion.")
    job.get_by_role("link", name="View recheck for #1", exact=True).click()
    expect(page).to_have_url(latest)
    expect(job.get_by_role("link", name="View Apply run")).to_be_visible()
    assert calls == [str(5000 + iid)] * 4


def test_whole_series_enrichment_job(authed_page, seeded_server, browser_name, monkeypatch):
    name = f"Whole {browser_name}"
    parent, _, _ = seeded_server.run_on_server(_seed(name))
    release = threading.Event()

    async def fetch_series(self, identifier, *, validator=None):
        return MetadataFetch(status=SourceStatus.NOT_FOUND)

    async def fetch_issue(self, identifier, *, validator=None):
        await asyncio.to_thread(release.wait, 12)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                source=MetadataSource.COMICVINE_LOCAL,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id=identifier,
                series_external_id=parent,
                issue_number_text="1",
                title="Whole series title",
                page_count=32,
            ),
        )

    monkeypatch.setattr(ComicVineLocalSource, "series", fetch_series)
    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch_issue)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    button = page.get_by_role("button", name="Preview whole series", exact=True)
    try:
        button.click()
        expect(page.get_by_role("progressbar", name="Records processed")).to_be_visible()
        expect(page.get_by_role("button", name="Pause", exact=True)).to_be_visible()
    finally:
        release.set()
    expect(page.get_by_role("table", name="Metadata preview")).to_contain_text("Whole series title")
    expect(page.locator("#enrichment-job")).to_contain_text("Apply will recheck 1 of 2 records")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="Apply 2 missing values across series").click()
    expect(page.locator("#enrichment-job")).to_contain_text("Filled 2 missing values")
    expect(page.get_by_role("table", name="Saved metadata")).to_contain_text("Whole series title")
    page.get_by_role("button", name="Preview again").click()
    expect(page.locator("#enrichment-job")).to_contain_text("0 suggested values")
    expect(page.get_by_role("button", name="Apply 2 missing values across series")).to_have_count(0)

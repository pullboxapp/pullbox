"""A confirmed release date reaches the real issue page and an explicit file write."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataSource
from pullbox.database import get_session_factory
from pullbox.models import LibraryFile, Series
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.metron import MetronSource
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.e2e.test_whats_new_exact_add import isolated_release_feed as isolated_release_feed
from tests.integration.metadata_identity.test_locg_issue_enrichment import DAY, issue_release, setup

pytestmark = pytest.mark.e2e


@pytest.mark.usefixtures("sync_disabled")
def test_release_date_refresh_then_write(authed_page, seeded_server, tmp_path, monkeypatch):
    factory = get_session_factory()
    path = tmp_path.resolve() / "issue.cbz"
    with ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", b"original page")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Number>1</Number></ComicInfo>")
    before = path.read_bytes(), path.stat().st_mtime_ns

    async def seed():
        async with factory.begin() as session:
            config = await session.scalar(
                select(MetadataSourceConfig).where(
                    MetadataSourceConfig.source == MetadataSource.METRON_API
                )
            )
            config.enabled = True
            config.credential_secret = encrypt_secret("test-only")
        disputed = issue_release(2000, issue_number="2", metron_issue_id=101)
        series_id, issue_id, data, _ = await setup(
            factory, count=2, rows=[issue_release(metron_issue_id=100), disputed]
        )
        async with factory.begin() as session:
            await WhatsNewCacheService().upsert_current_week(
                session,
                store_date=DAY,
                payload={"issues": [{**disputed, "store_date": "2026-10-07"}]},
            )
            root = LibraryRoot(name="Managed", path=str(path.parent))
            session.add(root)
            await session.flush()
            (await session.get(Series, series_id)).path = str(path.parent)
            session.add(
                LibraryFile(
                    issue_id=issue_id,
                    library_root_id=root.id,
                    file_path=str(path),
                    file_name=path.name,
                    file_format="cbz",
                    file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
                    file_size=path.stat().st_size,
                )
            )
        return issue_id, data.issues[0]

    issue_id, provider = _run_async_blocking(seed())

    async def issue_detail(self, external_id, *, validator=None):
        assert external_id == provider.external_id and provider.store_date is None
        return MetadataFetch(status=SourceStatus.OK, data=provider)

    monkeypatch.setattr(MetronSource, "issue", issue_detail)
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue_id}")
    stats = page.get_by_test_id("issue-detail-stat-strip")
    store = stats.locator("div").filter(has=page.get_by_text("Store Date", exact=True))
    expect(store).to_contain_text("Unknown")
    links = page.get_by_test_id("issue-metadata-links")
    with page.expect_response("**/refresh-metadata") as refreshed:
        links.get_by_role("button", name="Refresh metadata").click()
    assert refreshed.value.ok, refreshed.value.text()
    expect(store).to_contain_text(DAY.isoformat())
    links.get_by_text("Field Sources", exact=True).click()
    origin = links.get_by_role("row").filter(
        has=page.get_by_role("rowheader", name="Store Date", exact=True)
    )
    expect(origin.get_by_role("cell")).to_have_text("LOCG release context")

    page.get_by_role("button", name="Edit metadata", exact=True).click()
    page.get_by_role("button", name="Review comic file", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    field = editor.get_by_role("group", name="Store date", exact=True)
    expect(field.get_by_text("Saved source: LOCG release context", exact=True)).to_be_visible()
    expect(
        field.get_by_text("Written to MetronInfo.xml only. The cover date is unchanged.")
    ).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    page.get_by_role("button", name="Review comic file", exact=True).click()
    writer = page.get_by_role("dialog", name="Edit issue metadata")
    writer.get_by_role("button", name="Preview file changes").click()
    write = writer.get_by_role("button", name="Apply selected changes")
    expect(write).to_be_enabled()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    write.click()
    expect(writer.get_by_text("Library and comic file saved.", exact=True)).to_be_visible(
        timeout=30000
    )
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"original page"
        ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
        mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
        assert mi.findtext("StoreDate") == DAY.isoformat() and mi.find("CoverDate") is None
        assert all(ci.find(tag) is None for tag in ("Year", "Month", "Day", "StoreDate"))
    page.reload()
    links.get_by_text("Field Sources", exact=True).click()
    expect(origin.get_by_role("cell")).to_have_text("LOCG release context")

"""Resolve an imported comic's XML conflict through the real issue editor."""

from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models import Issue, LibraryFile
from pullbox.models.import_job import ImportedFile, ImportSourceType
from pullbox.services.import_catalog_hydration import run_pending_catalog_hydration
from pullbox.services.import_metadata_follow_up import count_failed_metadata_writes
from tests.e2e.conftest import _run_async_blocking, _running_live_server, _seed_usage_stats_choice
from tests.e2e.test_series_metadata_editor import _source
from tests.integration.metadata_identity.test_import_metadata_enrichment import full_issue
from tests.integration.metadata_identity.test_import_paired_pipeline import run_pipeline_import

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def seeded_server(browser_name):
    with _running_live_server() as url:
        httpx.post(
            f"{url}/api/v1/system/setup",
            json={
                "username": "admin",
                "password": "TestPassword1!",
                "confirm_password": "TestPassword1!",
            },
        ).raise_for_status()
        _run_async_blocking(_seed_usage_stats_choice())
        yield url


@pytest.mark.usefixtures("paired_import_writer_setting")
@pytest.mark.parametrize("paired_import_writer_setting", [False], indirect=True)
def test_manual_edit_clears_import_follow_up(authed_page, seeded_server, tmp_path, monkeypatch):
    factory = get_session_factory()

    async def import_pair():
        job, originals, _, service, _, _ = await run_pipeline_import(
            factory,
            tmp_path.resolve(),
            monkeypatch,
            source_type=ImportSourceType.FILESYSTEM,
            legacy_pair=True,
        )
        assert (
            await run_pending_catalog_hydration(factory, series_service=service._series_service)
            == 1
        )
        async with factory() as session:
            file = (
                await session.scalars(
                    select(ImportedFile)
                    .where(ImportedFile.import_job_id == job)
                    .order_by(ImportedFile.file_name)
                )
            ).first()
            assert file.diagnostics["comicinfo_enrichment"]["error"] == "paired_xml_review_required"
            library = await session.get(LibraryFile, file.library_file_id)
            return (
                job,
                file.id,
                file.matched_issue_id,
                Path(library.file_path),
                Path(file.file_path),
                originals,
            )

    job, file_id, issue_id, managed, source, originals = _run_async_blocking(import_pair())
    lookups = []

    async def imported_issue(self, provider_id, **kwargs):
        # The legacy detail page fills missing descriptions before the editor opens.
        lookups.append(provider_id)
        number = int(provider_id) - 456
        return full_issue(
            provider_id=provider_id,
            issue_number=number,
            issue_number_text=str(number),
            description=None,
            store_date=None,
            comicvine_url=None,
        )

    monkeypatch.setattr(
        "pullbox.providers.metadata.comicvine.ComicVineProvider.get_issue", imported_issue
    )
    before = managed.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/import?tab=collection&resume_job_id={job}&resume_step=5")
    page.get_by_role("link", name="Review follow-up", exact=True).click()
    follow_up_url = f"{seeded_server}/import?tab=follow-up&job_id={job}"
    expect(page).to_have_url(follow_up_url)
    card = page.get_by_test_id("import-follow-up-archive-metadata")
    card.get_by_role("button", name="Review files").click()
    expect(card.get_by_role("button", name="Retry metadata")).to_have_count(0)
    expect(card).to_contain_text(
        "Page count at last comparison: ComicInfo.xml would record 2; MetronInfo.xml recorded 12."
    )
    card.get_by_role("link", name="Open issue").click()
    expect(page.get_by_test_id("issue-detail-page")).to_be_visible()
    detail_lookups = list(lookups)
    page.get_by_role("button", name="Write file metadata", exact=True).click()
    page.get_by_role("button", name="Advanced fields", exact=True).click()
    assert lookups == detail_lookups
    dialog = page.get_by_role("dialog", name="Write file metadata")
    dialog.get_by_role("button", name="All fields", exact=True).click()
    _source(page, dialog, "Title", "ComicInfo.xml")
    _source(page, dialog, "Catalog page count", "Enter correction")
    dialog.get_by_label("New Catalog page count", exact=True).fill("2")
    with page.expect_response("**/metadata-editor/preview") as preview:
        dialog.get_by_role("button", name="Update preview", exact=True).click()
    assert preview.value.ok, preview.value.text()
    data = preview.value.json()
    assert data["ready"], [c["key"] for c in data["conflicts"] if not c["selected"]]
    apply = dialog.get_by_role("button", name="Apply selected changes", exact=True)
    expect(apply).to_be_enabled()
    assert managed.read_bytes() == before
    apply.click()
    expect(dialog.get_by_text("Both metadata files are up to date.", exact=True)).to_be_visible(
        timeout=30000
    )
    dialog.get_by_role("button", name="Close", exact=True).click()
    with ZipFile(managed) as archive:
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            xml = ElementTree.fromstring(archive.read(name))
            assert xml.findtext("PageCount") == "2"
            assert (
                xml.findtext("Title" if name == "ComicInfo.xml" else "Stories/Story")
                == "My local title 1"
            )
        with ZipFile(source) as original:
            for name in ("001.jpg", "002.jpg"):
                assert archive.read(name) == original.read(name)
    assert all(path.read_bytes() == data for path, data in originals.items())

    async def verify_accounting():
        async with factory() as session:
            assert (await session.get(Issue, issue_id)).page_count == 2
            file = await session.get(ImportedFile, file_id)
            assert file.diagnostics["comicinfo_enrichment"]["status"] == "superseded"
            assert await count_failed_metadata_writes(session, job) == 0

    _run_async_blocking(verify_accounting())
    page.go_back()
    expect(page).to_have_url(follow_up_url)
    expect(page.get_by_text("This import is resolved", exact=True)).to_be_visible()
    expect(card).to_have_count(0)

"""A disputed embedded ComicVine ID can be corrected or skipped in Step 3."""

from zipfile import ZipFile

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.core.library_policy import load_library_ingest_policy
from pullbox.database import get_session_factory
from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportJob, ImportSourceType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from pullbox.services.import_policy_snapshot import apply_ingest_policy_to_import_job
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.pages.import_page import ImportPage
from tests.integration.test_metron_folder_import import _archive, _service
from tests.unit.test_nonzip_metadata_writing import nonzip_archive

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("action", ["recheck", "skip"])
@pytest.mark.parametrize(
    "disagreement,suffix",
    [("paired_ids", ".cbz"), ("library_number", ".cbz"), ("paired_ids", ".cbt")],
)
def test_paired_ids_must_agree_before_recheck_can_match(
    authed_page, seeded_server, tmp_path, browser_name, action, disagreement, suffix
):
    base = 87930000 + 100 * (action == "skip") + 1000 * (browser_name == "firefox")
    if disagreement == "library_number":
        base += 2000
    if suffix == ".cbt":
        base += 4000
    source = tmp_path / "source"
    title = f"Harbor Lights {base}"
    path = source / f"{title} (2024) [cv-{base}]" / f"Harbor Lights 003{suffix}"

    def write_source(*, corrected):
        issue_id = base + (2 if disagreement == "paired_ids" and not corrected else 1)
        number = "3b" if disagreement == "library_number" and not corrected else "3"
        original = _archive(
            path,
            primary="Comic Vine",
            issue_id=str(issue_id),
            series_id=str(base),
            number=number,
            extra=f"<ComicInfo><Series>{title}</Series><Number>{number}</Number><Notes>[cv_vol_id:{base}]</Notes>"
            f"<Web>https://comicvine.gamespot.com/issue/4000-{base + 1}/</Web></ComicInfo>",
        )
        if suffix == ".cbt":
            with ZipFile(path) as archive:
                members = [(name, archive.read(name)) for name in archive.namelist()]
            nonzip_archive(path, members)
            return path.read_bytes()
        return original

    original = write_source(corrected=False)

    async def seed():
        async with get_session_factory()() as session:
            root = await session.scalar(
                select(LibraryRoot).where(LibraryRoot.name == "E2E Library")
            )
            series = Series(title=title, sort_title=title, comicvine_id=base, year_start=2024)
            session.add(series)
            await session.flush()
            issue = Issue(
                series_id=series.id,
                issue_number=3,
                comicvine_id=base + 1,
                status=IssueStatus.WANTED,
            )
            session.add(issue)
            await session.commit()
            service = _service()
            job = ImportJob(
                source_path=str(source),
                source_type=ImportSourceType.FILESYSTEM,
                target_library_root_id=root.id,
                min_files_per_series=1,
            )
            apply_ingest_policy_to_import_job(job, await load_library_ingest_policy(session))
            session.add(job)
            await session.commit()
            await service.start_scan(session, job.id)
            file = (
                await session.scalars(
                    select(ImportedFile).where(ImportedFile.import_job_id == job.id)
                )
            ).one()
            assert file.status == ImportedFileStatus.NO_MATCH
            return job.id, file.id, issue.id

    job, file_id, issue_id = _run_async_blocking(seed())
    page = authed_page
    page.goto(f"{seeded_server}/import?tab=collection&resume_job_id={job}&resume_step=3")
    review = ImportPage(page, seeded_server)
    review.click_review_control(page.get_by_test_id("import-review-lane-decide"))
    page.locator(
        '[data-testid="import-review-workspace-table"] button[aria-expanded="false"]'
    ).first.click()
    conflict = page.get_by_test_id("import-review-paired-identity-conflict")
    expect(conflict).to_contain_text(
        "ComicInfo.xml or MetronInfo.xml"
        if disagreement == "paired_ids"
        else "as #3B; the library lists it as #3."
    )
    expect(conflict.get_by_role("link")).to_have_count(0)
    if action == "skip":
        conflict.get_by_role("button", name="Skip this file").click()
    else:
        original = write_source(corrected=True)
        conflict.get_by_role("button", name="Recheck source").click()
        dialog = page.get_by_role("dialog", name="Recheck recorded path")
        dialog.get_by_role("button", name="Recheck recorded path").click()
        expect(dialog).not_to_be_visible()
        expect(page.get_by_test_id("import-review-lane-ready")).to_contain_text(
            "(1)", timeout=20000
        )
    expect(conflict).to_have_count(0, timeout=20000)

    async def verify_result():
        async with get_session_factory()() as session:
            file = await session.get(ImportedFile, file_id)
            if action == "skip":
                assert file.status == ImportedFileStatus.SKIPPED and file.matched_issue_id is None
            else:
                assert (
                    file.status == ImportedFileStatus.MATCHED and file.matched_issue_id == issue_id
                )

    _run_async_blocking(verify_result())
    assert path.read_bytes() == original

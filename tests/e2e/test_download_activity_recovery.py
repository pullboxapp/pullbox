"""Real download reconciliation, activity API and shell without a download client."""

import re
from dataclasses import replace

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.operation_progress import OperationProgress, OperationProgressState
from pullbox.models.operation_progress import OperationProgressType as Kind
from pullbox.services.download_operation_progress import build_download_operation_update
from pullbox.services.download_operation_reconciliation import reconcile_download_operations
from pullbox.services.operation_progress import OperationProgressUpdate, publish_operation_progress
from pullbox.services.operation_progress_dispatch import (
    drain_operation_progress_updates,
    queue_operation_progress,
)
from tests.direct_metadata_history_fixture import seed_direct_metadata_history
from tests.e2e.conftest import _run_async_blocking

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("metadata_review", [False, True], ids=["size", "metadata"])
def test_activity_view_opens_history_and_confirms_recovery(
    authed_page, seeded_server, metadata_review, tmp_path
):
    from datetime import UTC, datetime

    from pullbox.models import LibraryFile, LibraryRoot
    from pullbox.models.library import FileFormat

    async def seed():
        async with get_session_factory().begin() as session:
            series = Series(title="Thor Omnibus", sort_title="Thor Omnibus")
            session.add(series)
            await session.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            session.add(issue)
            await session.flush()
            download = DownloadHistory(
                issue_id=issue.id,
                title="Thor Omnibus #001.cbz",
                download_client=DownloadClientType.AIRDCPP,
                download_url="adc://test.invalid",
                downloaded_path="/Downloads/Thor Omnibus #001.cbz",
                final_path=str(tmp_path / "Thor Omnibus #001.cbz") if metadata_review else None,
                state=DownloadState.FAILED,
                error_message=(
                    "The download's embedded metadata disagrees with its library metadata."
                    if metadata_review
                    else "File safety: Archive decompressed size (2,489,078,729 bytes) "
                    "exceeds limit (2,097,152,000 bytes)"
                ),
            )
            session.add(download)
            if metadata_review:
                root = LibraryRoot(name="Thor review", path=str(tmp_path))
                session.add(root)
                await session.flush()
                session.add(
                    LibraryFile(
                        issue_id=issue.id,
                        library_root_id=root.id,
                        file_path=download.final_path,
                        file_name=download.title,
                        file_format=FileFormat.CBZ,
                        file_size=100,
                        file_modified_at=datetime.now(UTC),
                    )
                )
            await session.flush()
            await publish_operation_progress(
                session,
                OperationProgressUpdate(
                    operation_type=Kind.POST_PROCESSING,
                    operation_key=str(download.id),
                    revision=None,
                    state=OperationProgressState.FAILED,
                    phase="failed",
                    title=download.title,
                    detail_url="/downloads",
                    attention_required=True,
                ),
            )
            return series.id, download.id

    series_id, download_id = _run_async_blocking(seed())
    page = authed_page
    endpoint = f"/api/v1/downloads/{download_id}"
    approval_path = endpoint + (
        "/file-metadata/write" if metadata_review else "/allow-size-and-process"
    )
    sizes = {"expanded_bytes": 2_489_078_729, "limit_bytes": 2_097_152_000}
    page.route(f"**{approval_path}", lambda route: route.fulfill(json={"status": "queued"}))
    if metadata_review:
        mismatches = iter(["source", "formatting"])

        def preview(route):
            selected = route.request.post_data_json.get("choices", {}).get("issue.description")
            mismatch = next(mismatches, None) if selected else None
            source_value = "One.Two." if mismatch == "formatting" else "One.\n\nTwo."
            route.fulfill(
                json={
                    **sizes,
                    "ready": bool(selected),
                    "unchanged": False,
                    "changes": [],
                    "review_key": "a" * 64,
                    "conflicts": [
                        {
                            "key": "issue.description",
                            "label": "Issue description",
                            "selected": "library" if mismatch == "source" else selected,
                            "options": [
                                {"source": "library", "value": "One.Two.", "selectable": True},
                                {
                                    "source": "ComicInfo.xml",
                                    "value": source_value,
                                    "selectable": True,
                                },
                            ],
                        }
                    ],
                }
            )

        page.route(f"**{endpoint}/file-metadata/preview", preview)
    try:
        page.goto(f"{seeded_server}/series")
        page.get_by_test_id("header-activity").locator(":scope > button").click()
        entry = page.get_by_test_id("header-activity-operation").filter(has_text="Thor Omnibus")
        entry.get_by_role("link", name="View", exact=True).click()

        row = page.locator(f"#pp-history-item-{download_id}")
        action = "Review metadata" if metadata_review else "Allow once and process"
        icon = row.get_by_role("button", name=action)
        expect(icon).to_be_visible()
        assert icon.locator("svg").count() == 1
        icon.focus()
        icon.press("Enter")
        dialog = page.get_by_role("dialog", name=action)
        expect(dialog).to_contain_text(
            "2,489,078,729 expanded bytes" if metadata_review else "2,489,078,729 bytes"
        )
        if metadata_review:
            expect(dialog.get_by_role("button", name="Finish processing")).to_be_disabled()
            dialog.get_by_role("radio", name="ComicInfo.xml", exact=False).check()
            for _ in range(2):
                with page.expect_response(lambda rsp: rsp.url.endswith("/file-metadata/preview")):
                    dialog.get_by_role("button", name="Update preview").click()
                expect(dialog.get_by_role("alert")).to_contain_text("Update the preview again")
                expect(dialog.get_by_role("button", name="Finish processing")).to_be_disabled()
                expect(
                    dialog.get_by_role("radio", name="ComicInfo.xml", exact=False)
                ).to_be_checked()
            dialog.get_by_role("button", name="Update preview").click()
            expect(
                dialog.get_by_text("This summary will be written to both XML files.")
            ).to_be_visible()
            with page.expect_request(lambda request: request.url.endswith(approval_path)) as queued:
                dialog.get_by_role("button", name="Finish processing").click()
            assert queued.value.post_data_json == {
                **sizes,
                "review_key": "a" * 64,
                "choices": {"issue.description": "ComicInfo.xml"},
            }
            return
        expect(dialog).to_contain_text("Use the file already downloaded")
        with page.expect_request(lambda request: request.url.endswith(approval_path)) as queued:
            dialog.get_by_role("button", name="Allow once and process").click()
        assert queued.value.method == "POST"
        assert queued.value.post_data_json == sizes
    finally:

        async def cleanup():
            async with get_session_factory().begin() as session:
                await session.execute(
                    delete(OperationProgress).where(
                        OperationProgress.operation_type == Kind.POST_PROCESSING,
                        OperationProgress.operation_key == str(download_id),
                    )
                )
                await session.execute(
                    delete(LibraryFile).where(
                        LibraryFile.file_path == str(tmp_path / "Thor Omnibus #001.cbz")
                    )
                )
                await session.execute(delete(Series).where(Series.id == series_id))
                await session.execute(delete(LibraryRoot).where(LibraryRoot.path == str(tmp_path)))

        _run_async_blocking(cleanup())


def test_dismissal_keeps_original_until_explicit_removal(authed_page, seeded_server, tmp_path):
    from pullbox.models import LibraryFile, LibraryRoot
    from tests.integration.metadata_identity.test_post_processing_retention import retained

    async def seed():
        factory = get_session_factory()
        did, fid, path = await retained(factory, tmp_path)
        async with factory() as session:
            file = await session.get_one(LibraryFile, fid)
            issue = await session.get_one(Issue, file.issue_id)
            return did, fid, path, issue.series_id, file.library_root_id

    did, fid, path, sid, rid = _run_async_blocking(seed())
    before = path.read_bytes()
    page = authed_page
    try:
        page.goto(f"{seeded_server}/post-processing?tab=history&history_id={did}")
        action = page.get_by_test_id(f"pp-history-dismiss-{did}")
        action.click()
        dialog = page.get_by_role("dialog", name="Dismiss recovery?")
        dialog.get_by_role("button", name="Cancel").click()
        expect(action).to_be_visible()
        action.click()
        with page.expect_response(lambda r: r.url.endswith("/dismiss-recovery")) as response:
            dialog.get_by_role("button", name="Dismiss recovery").click()
        assert response.value.status == 204
        row = page.locator(f"#pp-history-item-{did}")
        expect(row).to_contain_text("Recovery dismissed")
        row.get_by_role("button", name="Toggle error details").click()
        expect(page.get_by_test_id(f"pp-history-error-detail-{did}")).to_contain_text(
            "Original failure"
        )
        row.get_by_role("button", name="Remove from history").click()
        with page.expect_response(
            lambda r: r.url.endswith(f"/history/post-processing/{did}")
        ) as response:
            page.get_by_role("dialog", name="Remove History Entry").get_by_role(
                "button", name="Remove"
            ).click()
        assert response.value.status == 204
        expect(row).to_have_count(0)
        assert path.read_bytes() == before
    finally:

        async def cleanup():
            async with get_session_factory().begin() as session:
                await session.execute(
                    delete(OperationProgress).where(
                        OperationProgress.operation_type == Kind.POST_PROCESSING,
                        OperationProgress.operation_key == str(did),
                    )
                )
                await session.execute(delete(LibraryFile).where(LibraryFile.id == fid))
                await session.execute(delete(Series).where(Series.id == sid))
                await session.execute(delete(LibraryRoot).where(LibraryRoot.id == rid))

        _run_async_blocking(cleanup())


def test_finish_recovery_verifies_existing_copy_in_history(authed_page, seeded_server, tmp_path):
    from pullbox.models import LibraryFile, LibraryRoot
    from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
    from tests.integration.metadata_identity.test_download_publication_recovery import (
        interrupted_download,
    )

    async def seed():
        return await interrupted_download(get_session_factory(), tmp_path)

    download_id, path, plan = _run_async_blocking(seed())
    before = path.stat(), path.read_bytes()
    page = authed_page
    try:
        page.goto(f"{seeded_server}/post-processing?tab=history&history_id={download_id}")
        row = page.locator(f"#pp-history-item-{download_id}")
        action = row.get_by_role("button", name="Finish recovery")
        action.click()
        dialog = page.get_by_role("dialog", name="Finish recovery")
        expect(dialog).to_contain_text("No comic will be downloaded or rewritten.")
        dialog.get_by_role("button", name="Cancel").click()
        action.click()
        with page.expect_response(
            lambda response: response.url.endswith("/finish-recovery")
        ) as result:
            dialog.get_by_role("button", name="Finish recovery").click()
        assert result.value.status == 200
        expect(row).to_contain_text("Imported")
        expect(action).to_have_count(0)
        assert (path.stat(), path.read_bytes()) == before
    finally:

        async def cleanup():
            binding = plan.target.binding
            async with get_session_factory().begin() as session:
                await session.execute(
                    delete(OperationProgress).where(
                        OperationProgress.operation_type == Kind.POST_PROCESSING,
                        OperationProgress.operation_key == str(download_id),
                    )
                )
                await session.execute(
                    delete(ArchiveMetadataPublication).where(
                        ArchiveMetadataPublication.library_file_id == binding.library_file_id
                    )
                )
                await session.execute(
                    delete(LibraryFile).where(LibraryFile.id == binding.library_file_id)
                )
                await session.execute(
                    delete(Series).where(Series.id == binding.metadata.series.local_id)
                )
                await session.execute(
                    delete(LibraryRoot).where(LibraryRoot.id == binding.library_root_id)
                )

        _run_async_blocking(cleanup())


def test_direct_history_review_uses_intervention_without_retry(
    authed_page, live_server, seeded_server
):
    async def seed():
        async with get_session_factory().begin() as session:
            series = Series(title="History recovery", sort_title="History recovery")
            session.add(series)
            await session.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            session.add(issue)
            await session.flush()
            history, pending, _ = await seed_direct_metadata_history(session, issue.id)
            return series.id, history.id, pending.id

    series_id, history_id, pending_id = live_server.run_on_server(seed())
    page = authed_page
    path = f"/api/v1/intervention/{pending_id}/file-metadata"
    calls = []

    def metadata(route):
        action = route.request.url.rsplit("/", 1)[1]
        calls.append(action)
        if action == "job":
            route.fulfill(json={"job": None, "resolved": False})
        elif action == "preview":
            selected = route.request.post_data_json.get("choices", {}).get("series.title")
            route.fulfill(
                json={
                    "file_name": "collection.cbr",
                    "review_key": "a" * 64,
                    "ready": bool(selected),
                    "unchanged": False,
                    "changes": [],
                    "conflicts": [
                        {
                            "key": "series.title",
                            "label": "Series title",
                            "selected": selected,
                            "options": [
                                {
                                    "source": "library",
                                    "value": "Captain America",
                                    "selectable": True,
                                },
                                {
                                    "source": "ComicInfo.xml",
                                    "value": "The Complete Collection",
                                    "selectable": True,
                                },
                            ],
                        }
                    ],
                }
            )
        else:
            assert action == "write"
            assert route.request.post_data_json == {
                "review_key": "a" * 64,
                "choices": {"series.title": "ComicInfo.xml"},
            }
            route.fulfill(status=202, json={"job_id": "test-job", "state": "QUEUED"})

    page.route(f"**{path}/*", metadata)
    try:
        page.goto(f"{seeded_server}/post-processing?tab=history&history_id={history_id}")
        row = page.locator(f"#pp-history-item-{history_id}")
        expect(row.get_by_role("button", name="Retry processing")).to_have_count(0)
        review = row.get_by_role("button", name="Review metadata")
        review.click()
        dialog = page.get_by_role("dialog", name="Recover downloaded file")
        finish = dialog.get_by_role("button", name="Finish recovery", exact=True)
        expect(dialog.get_by_text("Choices needed: Series title.")).to_be_visible()
        expect(finish).to_be_disabled()
        assert page.evaluate("postProcessingHistoryRefreshEnabled()") is False
        dialog.get_by_role("button", name="Close", exact=True).click()
        expect(review).to_be_focused()
        assert calls == ["job", "preview"]
        review.click()
        dialog.get_by_role("radio", name="ComicInfo.xml", exact=False).check()
        expect(finish).to_be_disabled()
        dialog.get_by_role("button", name="Update preview").click()
        with page.expect_request(lambda req: req.url.endswith(path + "/write")):
            finish.click()
        assert calls[:6] == ["job", "preview", "job", "preview", "preview", "write"]
    finally:

        async def cleanup():
            async with get_session_factory().begin() as session:
                await session.execute(delete(Series).where(Series.id == series_id))

        live_server.run_on_server(cleanup())


@pytest.fixture
def downloads(seeded_server):
    async def seed():
        rows = []
        series_ids = []
        async with get_session_factory().begin() as session:
            for title, number, state in (
                ("Sunstone", 7, DownloadState.RETRY_PENDING),
                ("Excalibur", 12, DownloadState.QUEUED),
                ("Continuing transfer", 1, DownloadState.DOWNLOADING),
            ):
                series = Series(title=title, sort_title=title.lower())
                session.add(series)
                await session.flush()
                series_ids.append(series.id)
                issue = Issue(series_id=series.id, issue_number=number)
                session.add(issue)
                await session.flush()
                owner = DownloadHistory(
                    title=f"{title} #{number}",
                    issue_id=issue.id,
                    state=state,
                    download_client=DownloadClientType.AIRDCPP,
                    download_url="adc://test.invalid",
                )
                session.add(owner)
                await session.flush()
                update = build_download_operation_update(owner)
                if state == DownloadState.QUEUED:
                    update = replace(update, phase="mutation_pending")
                await publish_operation_progress(session, update)
                rows.append((owner.id, update))
        return rows, series_ids

    async def cleanup():
        async with get_session_factory().begin() as session:
            await session.execute(
                delete(OperationProgress).where(
                    OperationProgress.operation_type == Kind.DOWNLOAD,
                    OperationProgress.operation_key.in_([str(key) for key, _ in rows]),
                )
            )
            await session.execute(delete(Series).where(Series.id.in_(series_ids)))

    rows, series_ids = _run_async_blocking(seed())
    try:
        yield rows
    finally:
        _run_async_blocking(cleanup())


def test_reconciled_cancel_and_dismissed_failure_stay_out_after_late_callbacks(
    authed_page, seeded_server, downloads
):
    page = authed_page
    page.goto(f"{seeded_server}/series")
    button = page.get_by_test_id("header-activity").locator(":scope > button")
    panel = page.get_by_test_id("header-activity-popover")
    # A recently completed utility can still be visible alongside these transfers.
    entries = panel.get_by_test_id("header-activity-operation").filter(
        has_text=re.compile(r"Sunstone #7|Excalibur #12|Continuing transfer #1")
    )
    expect(button).to_have_accessible_name("Background activity: 3 background operations active")
    button.click()
    expect(entries).to_have_count(3)

    async def reconcile():
        async with get_session_factory().begin() as session:
            for (key, _), reason in zip(
                downloads[:2], ("No download client available", "Cancelled by user"), strict=True
            ):
                owner = await session.get(DownloadHistory, key)
                owner.state = DownloadState.FAILED
                owner.error_message = reason
            await session.flush()
            assert await reconcile_download_operations(session) == 2

    _run_async_blocking(reconcile())
    expect(button).to_have_accessible_name(
        "Background activity: 1 activity needs attention", timeout=8000
    )
    failed = entries.filter(has_text="Sunstone #7")
    expect(failed).to_contain_text("No download client available")
    cancelled = entries.filter(has_text="Excalibur #12")
    expect(cancelled).to_contain_text("Cancelled by user")
    failed.get_by_role("button", name="Dismiss notification").click()
    expect(failed).to_have_count(0)
    expect(cancelled).to_have_count(0, timeout=22000)

    async def late_callbacks():
        for _, update in downloads[:2]:
            await queue_operation_progress(update)
        await drain_operation_progress_updates()

    _run_async_blocking(late_callbacks())
    page.reload()
    expect(button).to_have_accessible_name("Background activity: 1 background operation active")
    button.click()
    expect(entries.filter(has_text="Continuing transfer #1")).to_be_visible()
    snapshot = page.request.get(f"{seeded_server}/api/v1/activity").json()
    assert [
        (row["title"], row["state"])
        for row in snapshot["operations"]
        if row["operation_type"] == Kind.DOWNLOAD.value
    ] == [("Continuing transfer #1", OperationProgressState.RUNNING.value)]
    expect(entries).to_have_count(1)

"""Resume the original series edit after losing its worker, not the published comic."""

import asyncio
import multiprocessing
import os
from pathlib import Path
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from playwright.sync_api import expect
from sqlalchemy.engine import make_url

from pullbox.database import get_session_factory
from pullbox.utilities.executors import series_metadata_propagation as executor
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType
from tests.e2e.test_series_propagation_retry import paired_series as paired_series
from tests.e2e.test_series_propagation_retry import preview_existing_differences, signature
from tests.e2e.test_series_sidecar_recovery import managed_series as managed_series
from tests.integration.postgres_import_workload import _comic

pytestmark = pytest.mark.e2e
_INTERRUPTED = 72


def _worker(issue_id, boundary):
    db = Path(make_url(os.environ["PULLBOX_DB_URL"]).database)
    assert db.name == "e2e_test.db" and db.parent.name.startswith("pullbox-e2e-")
    manager = JobQueueManager(get_session_factory())
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    if boundary == "recover":
        asyncio.run(manager.recover_and_dispatch())
        return
    if boundary == "after_replace":
        from pullbox.services import issue_file_metadata

        publish = issue_file_metadata.publish_archive_publication

        async def interrupt_transaction(session, operation):
            receipt = await publish(session, operation)
            if receipt.plan.target.binding.metadata.issues[0].local_id == issue_id:
                os._exit(_INTERRUPTED)
            return receipt

        issue_file_metadata.publish_archive_publication = interrupt_transaction
        asyncio.run(manager.dispatch_next())
        return
    process_item = executor.process_projection

    async def interrupt_before_item_receipt(item, config, *args):
        result = await process_item(item, config, *args)
        target = config["series_propagation"]["targets"][item["target_index"]]
        if target["issue_id"] == issue_id and result.after_state.get("outcome") in {
            "written",
            "ready",
        }:
            os._exit(_INTERRUPTED)  # No item result or graceful worker teardown.
        return result

    executor.process_projection = interrupt_before_item_receipt
    asyncio.run(manager.dispatch_next())


def _run_worker(issue_id, boundary="before_item_result"):
    process = multiprocessing.get_context("spawn").Process(
        target=_worker, args=(issue_id, boundary)
    )
    process.start()
    try:
        process.join(30)
        assert process.exitcode == (0 if boundary == "recover" else _INTERRUPTED)
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


@pytest.mark.parametrize("boundary", ["after_replace", "before_item_result"])
def test_restart_after_publication_offers_explicit_resume_without_rewriting(
    authed_page, seeded_server, paired_series, monkeypatch, boundary
):
    import pullbox.api.v1.series_metadata_links as api

    series_id, sidecar, paths, ids = paired_series
    originals = [signature(p) for p in [*paths, sidecar]]
    with ZipFile(paths[0]) as comic:
        pages = {name: comic.read(name) for name in comic.namelist() if name.endswith(".png")}
    assert pages
    page = authed_page
    page.goto(f"{seeded_server}/series/{series_id}")
    preview_existing_differences(page, seeded_server, series_id)
    open_dialog = page.get_by_role("button", name="Review comic files", exact=True)
    open_dialog.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    dialog.get_by_label("Series name", exact=True).check()
    dialog.get_by_role("button", name="Preview comic files").click()
    dialog.get_by_role("checkbox", name="Update Issue 2", exact=True).uncheck(timeout=20000)
    endpoint = f"{seeded_server}/api/v1/series/{series_id}/metadata-propagation/job"
    with monkeypatch.context() as held:
        held.setattr(api, "_schedule_dispatch", lambda manager: None)
        dialog.get_by_role("button", name="Update 1 selected file", exact=True).click()
        expect(dialog.get_by_text("Updating approved files...", exact=True)).to_be_visible()
        job_id = page.request.get(endpoint).json()["job"]["id"]
        _run_worker(ids[0], boundary)
        published = [signature(p) for p in [*paths, sidecar]]
        assert published[0] != originals[0] and published[1:] == originals[1:]
        with ZipFile(paths[0]) as comic:
            assert fromstring(comic.read("ComicInfo.xml")).findtext("Series") == "Planet Atmos"
            assert (
                fromstring(comic.read("MetronInfo.xml")).findtext("Series/Name") == "Planet Atmos"
            )
            assert {n: comic.read(n) for n in comic.namelist() if n.endswith(".png")} == pages
        _run_worker(ids[0], "recover")
    report = page.request.get(endpoint).json()
    assert report["job"]["state"] == "PAUSED" and report["job"]["id"] == job_id
    page.reload()
    open_dialog.click()
    resume = dialog.get_by_role("button", name="Resume update", exact=True)
    expect(dialog.get_by_role("status").filter(has_text="Update paused")).to_be_visible()
    expect(resume).to_be_enabled()
    expect(dialog.get_by_role("button", name="Preview comic files")).to_be_hidden()
    assert [signature(p) for p in [*paths, sidecar]] == published
    resume.click()
    expect(dialog.get_by_role("status").filter(has_text="1 updated")).to_be_visible(timeout=20000)
    report = page.request.get(endpoint).json()
    assert report["job"]["state"] == "COMPLETED" and report["job"]["id"] == job_id
    assert report["counts"] == {"written": 1} and report["targets"][0]["issue_id"] == ids[0]
    assert [signature(p) for p in [*paths, sidecar]] == published


def test_resuming_a_preview_restores_choices_but_never_approves_a_write(
    authed_page, seeded_server, paired_series, monkeypatch
):
    import pullbox.api.v1.series_metadata_links as api

    series_id, sidecar, paths, ids = paired_series
    before = [signature(p) for p in [*paths, sidecar]]
    page = authed_page
    page.goto(f"{seeded_server}/series/{series_id}")
    preview_existing_differences(page, seeded_server, series_id)
    opener = page.get_by_role("button", name="Review comic files", exact=True)
    opener.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    dialog.get_by_label("Series name", exact=True).check()
    with monkeypatch.context() as held:
        held.setattr(api, "_schedule_dispatch", lambda manager: None)
        dialog.get_by_role("button", name="Preview comic files").click()
        expect(dialog.get_by_text("Checking comic files...", exact=True)).to_be_visible()
        _run_worker(ids[0])
        _run_worker(ids[0], "recover")
    page.reload()
    opener.click()
    expect(dialog.get_by_role("status").filter(has_text="Preview paused")).to_be_visible()
    expect(dialog.get_by_role("button", name="Resume update")).to_be_hidden()
    dialog.get_by_role("button", name="Resume preview").press("Enter")
    expect(dialog.get_by_role("button", name="Update 2 selected files")).to_be_enabled(
        timeout=20000
    )
    expect(dialog.get_by_role("checkbox", name="Update Issue 1", exact=True)).to_be_checked()
    expect(dialog.get_by_role("checkbox", name="Update Issue 2", exact=True)).to_be_checked()
    assert [signature(p) for p in [*paths, sidecar]] == before


def test_changed_file_after_restart_can_be_reviewed_and_left_out_of_the_next_write(
    authed_page, seeded_server, paired_series, monkeypatch
):
    import pullbox.api.v1.series_metadata_links as api

    series_id, sidecar, paths, ids = paired_series
    page = authed_page
    url = f"{seeded_server}/series/{series_id}"
    endpoint = f"{seeded_server}/api/v1/series/{series_id}/metadata-propagation"
    page.goto(url)
    preview_existing_differences(page, seeded_server, series_id)
    opener = page.get_by_role("button", name="Review comic files", exact=True)
    opener.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    preview = dialog.get_by_role("button", name="Preview comic files")
    dialog.get_by_label("Series name", exact=True).check()
    preview.click()
    dialog.get_by_role("checkbox", name="Update Issue 2", exact=True).uncheck(timeout=20000)
    with monkeypatch.context() as held:
        held.setattr(api, "_schedule_dispatch", lambda manager: None)
        dialog.get_by_role("button", name="Update 1 selected file", exact=True).click()
        expect(dialog.get_by_text("Updating approved files...", exact=True)).to_be_visible()
        _run_worker(ids[0], "after_replace")
        external = paths[0].with_name("external replacement.cbz")
        _comic(external, "1", series="External replacement", colors=("green", "red"))
        external.replace(paths[0])
        preserved = [signature(p) for p in [*paths, sidecar]]
        _run_worker(ids[0], "recover")
    report = page.request.get(endpoint + "/job").json()
    assert report["job"]["state"] == "FAILED"
    assert report["counts"] == {"attention": 1} and not report["retryable"]
    assert report["targets"][0]["issue_id"] == ids[0]
    page.reload()
    opener.click()
    row = dialog.get_by_role("article").filter(has_text="Issue 1")
    expect(row).to_contain_text("left unchanged")
    expect(dialog.get_by_role("button", name="Retry unfinished files")).to_be_hidden()
    row.get_by_role("link", name="Review issue").click()
    expect(page).to_have_url(f"{seeded_server}/issues/{ids[0]}")
    expect(page.get_by_test_id("issue-library-file-path-panel")).to_contain_text(str(paths[0]))
    assert [signature(p) for p in [*paths, sidecar]] == preserved
    page.goto(url)
    opener.click()
    preview.click()
    expect(dialog.get_by_role("checkbox", name="Update Issue 2", exact=True)).to_be_checked(
        timeout=20000
    )
    expect(row).to_contain_text("left unchanged")
    expect(row.get_by_role("checkbox")).to_have_count(0)
    dialog.get_by_role("button", name="Update 1 selected file", exact=True).click()
    expect(dialog.get_by_role("status").filter(has_text="1 updated")).to_be_visible(timeout=20000)
    after = [signature(p) for p in [*paths, sidecar]]
    assert after[0] == preserved[0] and after[1] != preserved[1] and after[2:] == preserved[2:]

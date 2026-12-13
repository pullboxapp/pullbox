"""A retry recovers only an unfinished issue and reports the whole approved selection."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.utilities.executors import series_metadata_propagation as executor
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_series_sidecar_recovery import managed_series as managed_series
from tests.integration.postgres_import_workload import _comic

pytestmark = pytest.mark.e2e


def preview_existing_differences(page, server, series_id):
    """Start from an existing discrepancy, not a permanent file action."""
    result = page.request.post(
        f"{server}/api/v1/series/{series_id}/metadata-propagation/preview",
        data={"fields": ["title"]},
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert result.status == 202, result.text()
    page.reload()


def signature(path):
    return path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns


@pytest.fixture
def paired_series(managed_series):
    series_id, sidecar = managed_series
    paths = [sidecar.with_name(f"Issue {n}.cbz") for n in (1, 2, 3)]

    async def seed():
        ids = []
        async with get_session_factory().begin() as session:
            series = await session.get(Series, series_id)
            for n, path in enumerate(paths, 1):
                _comic(path, str(n), series="Old title")
                with ZipFile(path, "a") as archive:
                    archive.writestr(
                        "MetronInfo.xml",
                        f"<MetronInfo><Series><Name>Old title</Name></Series>"
                        f"<Number>{n}</Number></MetronInfo>",
                    )
                # Opening the recovery issue must not request missing details for synthetic IDs.
                issue = Issue(
                    series_id=series_id,
                    issue_number=n,
                    issue_number_text=str(n),
                    description="Existing library summary",
                )
                session.add(issue)
                await session.flush()
                ids.append(issue.id)
                issue.comicvine_id = 93000000 + issue.id
                session.add(
                    IssueExternalIdentity(
                        issue_id=issue.id,
                        identity_namespace="comicvine",
                        external_id=str(issue.comicvine_id),
                        verification_state="verified",
                        evidence_kind="provider_result",
                    )
                )
                session.add(
                    LibraryFile(
                        issue_id=issue.id,
                        library_root_id=series.library_root_id,
                        file_path=str(path),
                        file_name=path.name,
                        file_size=path.stat().st_size,
                        file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
                        file_format=FileFormat.CBZ,
                        storage_mode=LibraryFileStorageMode.REFERENCED
                        if n == 3
                        else LibraryFileStorageMode.MANAGED,
                    )
                )
        return ids

    return series_id, sidecar, paths, _run_async_blocking(seed())


def test_retry_recovers_one_journal_and_retains_the_selected_issue_results(
    authed_page, seeded_server, paired_series, monkeypatch
):
    series_id, sidecar, paths, ids = paired_series
    before = [signature(p) for p in paths]
    sidecar_before = signature(sidecar)
    pages = []
    for path in paths:
        with ZipFile(path) as archive:
            pages.append({n: archive.read(n) for n in archive.namelist() if n.endswith(".png")})
    writes = []
    writer = executor.write_file_metadata

    async def lost_response(factory, issue_id, key, operation_id, **kwargs):
        outcome = await writer(factory, issue_id, key, operation_id, **kwargs)
        writes.append((issue_id, operation_id, outcome))
        if issue_id == ids[1] and outcome == "written":
            raise OSError("Lost job response after durable publication")
        return outcome

    monkeypatch.setattr(executor, "write_file_metadata", lost_response)
    page = authed_page
    page.goto(f"{seeded_server}/series/{series_id}")
    preview_existing_differences(page, seeded_server, series_id)
    opener = page.get_by_role("button", name="Review comic files", exact=True)
    opener.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    preview = dialog.get_by_role("button", name="Preview comic files", exact=True)
    dialog.get_by_label("Series name", exact=True).check()
    preview.click()
    blocked = dialog.get_by_role("article").filter(has_text="Issue 3")
    expect(blocked.get_by_role("link", name="Review issue")).to_have_attribute(
        "href", f"/issues/{ids[2]}", timeout=15000
    )
    expect(blocked).to_contain_text("kept in place")
    expect(dialog.get_by_test_id("series-propagation-results")).to_contain_text("Ready to update")
    assert [signature(p) for p in paths] == before
    dialog.get_by_role("button", name="Update 2 selected files", exact=True).click()
    retry = dialog.get_by_role("button", name="Retry unfinished files", exact=True)
    expect(retry).to_be_enabled(timeout=20000)
    updated = [signature(p) for p in paths]
    assert updated[0] != before[0] and updated[1] != before[1] and updated[2] == before[2]
    retry.click()
    expect(dialog.get_by_role("article").filter(has_text="Issue 2")).to_contain_text(
        "Updated", timeout=20000
    )
    assert [signature(p) for p in paths] == updated
    assert sorted((issue, result) for issue, _, result in writes) == sorted(
        [(ids[0], "written"), (ids[1], "written"), (ids[1], "recovered")]
    )
    assert len({op for issue, op, _ in writes if issue == ids[1]}) == 1
    expect(dialog.get_by_role("status").filter(has_text="2 updated")).to_be_visible()
    expect(dialog.get_by_role("article").filter(has_text="Issue 1")).to_contain_text("Updated")
    expect(retry).to_be_hidden()
    preview.click()
    expect(dialog.get_by_role("status").filter(has_text="2 already current")).to_be_visible()
    expect(blocked.get_by_role("link", name="Review issue")).to_be_visible()
    page.reload()
    opener.click()
    expect(dialog.get_by_role("status").filter(has_text="2 already current")).to_be_visible()
    for i, path in enumerate(paths):
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert (
                ci.findtext("Series")
                == mi.findtext("Series/Name")
                == ("Old title" if i == 2 else "Planet Atmos")
            )
            assert {n: archive.read(n) for n in archive.namelist() if n.endswith(".png")} == pages[
                i
            ]
    assert [signature(p) for p in paths] == updated and signature(sidecar) == sidecar_before


def test_cancel_before_worker_starts_reopens_with_explicit_selected_file_retry(
    authed_page, seeded_server, paired_series, monkeypatch
):
    import pullbox.api.v1.series_metadata_links as api

    series_id, sidecar, paths, _ = paired_series
    before = [signature(p) for p in [*paths, sidecar]]
    page = authed_page
    page.goto(f"{seeded_server}/series/{series_id}")
    preview_existing_differences(page, seeded_server, series_id)
    open_dialog = page.get_by_role("button", name="Review comic files", exact=True)
    open_dialog.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    dialog.get_by_label("Series name", exact=True).check()
    dialog.get_by_role("button", name="Preview comic files", exact=True).click()
    dialog.get_by_role("checkbox", name="Update Issue 2", exact=True).uncheck(timeout=20000)
    with monkeypatch.context() as held:
        held.setattr(api, "_schedule_dispatch", lambda manager: None)
        dialog.get_by_role("button", name="Update 1 selected file", exact=True).click()
        dialog.get_by_role("button", name="Cancel unfinished files", exact=True).click()
        expect(dialog.get_by_role("status").filter(has_text="1 cancelled")).to_be_visible()
        page.reload()
        open_dialog.click()
        expect(dialog.get_by_role("article")).to_have_count(1)
        expect(dialog.get_by_role("article")).to_contain_text("Issue 1")
        expect(dialog.get_by_role("article")).to_contain_text("Cancelled")
        assert [signature(p) for p in [*paths, sidecar]] == before
    dialog.get_by_role("button", name="Retry unfinished files", exact=True).click()
    expect(dialog.get_by_role("status").filter(has_text="1 updated")).to_be_visible(timeout=20000)
    with ZipFile(paths[0]) as comic:
        assert fromstring(comic.read("ComicInfo.xml")).findtext("Series") == "Planet Atmos"
        assert fromstring(comic.read("MetronInfo.xml")).findtext("Series/Name") == "Planet Atmos"
    assert [signature(p) for p in [*paths[1:], sidecar]] == before[1:]

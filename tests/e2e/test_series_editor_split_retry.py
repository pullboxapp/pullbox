"""A real series editor retry reports all reviewed folders but writes only unfinished ones."""

import json
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services import series_sidecar
from tests.e2e.conftest import _TEST_COVER_PNG, _run_async_blocking
from tests.e2e.test_series_sidecar_recovery import managed_series as managed_series

pytestmark = pytest.mark.e2e


def signature(path):
    stat = path.stat()
    return path.read_bytes(), stat.st_ino, stat.st_mtime_ns


def test_retry_preserves_completed_and_reference_only_folder_receipts(
    authed_page, seeded_server, managed_series, tmp_path, monkeypatch
):
    page = authed_page
    series_id, primary = managed_series
    second, reference = (tmp_path / name / "series.json" for name in ("Second", "Keep in place"))
    folders = [primary.parent, second.parent, reference.parent]
    archives = []
    for n, folder in enumerate(folders, 1):
        folder.mkdir(exist_ok=True)
        path = folder / f"Issue {n}.cbz"
        with ZipFile(path, "x") as comic:
            comic.writestr("page.png", _TEST_COVER_PNG)
        archives.append(path)
    reference.write_bytes(b'{"custom":"reference only"}')
    untouched = {p: signature(p) for p in [*archives, reference]}

    async def register():
        async with get_session_factory().begin() as session:
            series = await session.get(Series, series_id)
            for n, path in enumerate(archives, 1):
                issue = Issue(series_id=series_id, issue_number=n)
                session.add(issue)
                await session.flush()
                session.add(
                    LibraryFile(
                        issue_id=issue.id,
                        library_root_id=series.library_root_id,
                        file_path=str(path),
                        file_name=path.name,
                        file_size=path.stat().st_size,
                        file_modified_at=datetime.now(UTC),
                        file_format=FileFormat.CBZ,
                        storage_mode=LibraryFileStorageMode.REFERENCED
                        if path.parent == reference.parent
                        else LibraryFileStorageMode.MANAGED,
                    )
                )

    _run_async_blocking(register())
    attempts = []
    publish = series_sidecar._publish

    def fail_once(target, directory, stage):
        folder = target.location.directory
        attempts.append(folder)
        if folder == str(second.parent) and attempts.count(folder) == 1:
            raise OSError("Simulated second-folder write failure")
        return publish(target, directory, stage)

    monkeypatch.setattr(series_sidecar, "_publish", fail_once)
    page.goto(f"{seeded_server}/series/{series_id}")
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit series metadata")
    dialog.get_by_label("New Description", exact=True).fill("Reviewed split-folder description")
    targets = dialog.get_by_test_id("series-editor-targets")

    def row(path):
        return targets.get_by_text(str(path.parent), exact=True).locator("..")

    expect(targets).to_be_hidden()
    expect(dialog.get_by_role("group", name="Save to")).to_contain_text("kept in place")
    assert not attempts and not second.exists()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    retry = dialog.get_by_role("button", name="Retry unfinished sidecars", exact=True)
    expect(retry).to_be_enabled(timeout=20000)
    outcome = dialog.get_by_role("status")
    expect(outcome).to_have_text(
        "Library changes are saved. 1 file needs a retry. 1 folder was left unchanged."
    )
    expect(dialog.get_by_text("Unlock a field to edit it.", exact=False)).to_be_hidden()
    expect(dialog.locator("footer").get_by_role("button")).to_have_text(["Back", "Close"])
    expect(row(primary)).to_contain_text("Written")
    expect(row(second)).to_contain_text("Needs attention")
    expect(row(reference)).to_contain_text("Left unchanged")
    completed = signature(primary)
    assert not second.exists()
    page.reload()
    trigger.click()
    dialog.get_by_role("button", name="Review unfinished save").click()
    expect(row(primary)).to_contain_text("Written")
    expect(row(second)).to_contain_text("Needs attention")
    expect(row(reference)).to_contain_text("kept in place")
    retry.click()
    expect(row(second)).to_contain_text("Written", timeout=20000)
    assert signature(primary) == completed
    assert {p: signature(p) for p in untouched} == untouched
    assert attempts.count(str(primary.parent)) == 1
    assert attempts.count(str(second.parent)) == 2 and len(attempts) == 3
    a, b = (json.loads(p.read_bytes()) for p in (primary, second))
    assert a["custom"] == "keep me" and a["pullbox"] == b["pullbox"]
    assert b["pullbox"]["snapshot"]["values"]["description"] == "Reviewed split-folder description"
    expect(outcome).to_have_text("Library changes are saved. 1 folder was left unchanged.")
    back = dialog.locator("footer").get_by_role("button", name="Back")
    back.click()
    description = dialog.get_by_label("New Description", exact=True)
    expect(description).to_have_value("Reviewed split-folder description")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    expect(dialog.get_by_role("button", name="Review unfinished save")).to_be_hidden()
    dialog.locator("footer").get_by_role("button", name="Close").click()
    trigger.click()
    expect(description).to_be_visible()
    expect(targets).to_be_hidden()
    page.reload()
    trigger.click()
    expect(description).to_be_visible()
    expect(dialog.get_by_role("button", name="View last save")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Review unfinished save")).to_be_hidden()
    expect(retry).to_be_hidden()
    expect(back).to_be_hidden()

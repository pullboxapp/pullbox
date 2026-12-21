"""Edition decisions must outlive the import workspace."""

import os
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models.import_job import ImportedFile, ImportedFileStatus
from pullbox.models.issue import Issue, IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import LibraryFile
from pullbox.models.series import SeriesType
from pullbox.schemas.import_job import ConfirmImportRequest, ImportJobCreate
from pullbox.services.import_native_issue_choices import (
    assign_native_issue,
    native_issue_choice,
    native_review_context,
)
from pullbox.services.import_review_scope import sign_review_scope
from pullbox.services.publication_classification import classification
from pullbox.services.series_rescan import plan_series_rescan
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from tests.integration.test_metron_folder_import import _archive, _service, _setup
from tests.ui.test_import_edition_review import second_knight


async def _execute(session, service, job_id, row):
    await service.update_file_selection(session, job_id, row.id, include_in_import=True)
    await service.confirm_import(
        session, job_id, ConfirmImportRequest(series_ids=[row.import_series_id])
    )
    await service.run_import(session, job_id)
    await session.refresh(row)
    return await session.scalar(select(LibraryFile))


async def _review(session, tmp_path):
    job_id, fid, iid, path, _ = await second_knight(session, tmp_path, "metron")
    job, parent, file, series, _ = await native_review_context(session, job_id, fid)
    issue = await session.get(Issue, iid)
    choice = await native_issue_choice(session, job, parent, file, series, issue, 3)
    token = await sign_review_scope(session, choice.scope)
    await assign_native_issue(session, job_id, fid, iid, token, 3)
    await session.commit()
    return job_id, file, issue, path


async def test_confirmed_edition_survives_import_and_rescan(db_session, tmp_path):
    session = db_session
    job, row, issue, source = await _review(session, tmp_path)
    original = source.read_bytes()
    saved = await _execute(session, _service(), job, row)
    assert row.status == ImportedFileStatus.IMPORTED, row.error_message
    assert saved.issue_id == issue.id
    stamp = saved.naming_snapshot["publication"]
    assert stamp["binding"] == "hardcover" and stamp["reviewed"]
    assert "HC" in saved.file_name
    assert source.read_bytes() == original
    series = issue.series
    assert (await classification(session, series, issue.id)).binding == "hardcover"
    assert series.binding is None
    path = Path(saved.file_path)
    assert path.parent == Path(series.path)
    with ZipFile(path) as cbz:
        assert b"Trade Paperback" in cbz.read("ComicInfo.xml")
    context = await SeriesRescanExecutor().build_job_context(session, {"series_id": series.id})
    with pytest.MonkeyPatch.context() as patch:
        now = time.time()
        patch.setattr("pullbox.services.series_rescan.time.time", lambda: now + 60)
        plan = plan_series_rescan(context)
    assert len(plan) == 1 and plan[0]["outcome"] == "register", plan
    assert plan[0]["issue_id"] == issue.id
    assert plan[0]["registered_id"] == saved.id
    assert (await apply_rescan_match(session, series.id, plan[0]))[0] == "unchanged"
    saved.naming_snapshot = {
        **saved.naming_snapshot,
        "publication": {**stamp, "binding": "trade_paperback"},
    }
    await session.flush()
    assert (await apply_rescan_match(session, series.id, plan[0]))[0] == "review"
    with ZipFile(path, "a") as cbz:
        cbz.writestr("additional.jpg", b"changed after placement")
    os.utime(path, (time.time() - 90,) * 2)
    (changed,) = plan_series_rescan(context)
    assert changed["outcome"] == "review" and "changed" in changed["reason"]


async def test_target_binding_change_after_confirmation_stops_placement(db_session, tmp_path):
    session = db_session
    job, row, issue, source = await _review(session, tmp_path)
    session.add(IssueEdition(issue_id=issue.id, edition_key="library", edition_format="TPB"))
    await session.commit()
    saved = await _execute(session, _service(), job, row)
    assert saved is None and source.is_file()
    assert row.status != ImportedFileStatus.IMPORTED
    assert "edition" in row.error_message.lower()


@pytest.mark.parametrize(("tag", "binding"), [("HC", "hardcover"), ("TPB", "trade_paperback")])
async def test_omnibus_binding_and_book_number_do_not_replace_series_type(
    db_session, tmp_path, tag, binding
):
    session = db_session
    root, series, issue = await _setup(session, tmp_path, number="1")
    series.series_type = SeriesType.OMNIBUS
    issue.issue_type = IssueType.OMNIBUS
    await session.commit()
    path = tmp_path / "source" / f"Harbor Lights (2024) Omnibus {tag} Book 2.cbz"
    original = _archive(path, number="1")
    service = _service()
    job = await service.create_job(
        session,
        ImportJobCreate(
            source_path=str(path.parent), source_type="filesystem", target_library_root_id=root.id
        ),
    )
    await service.start_scan(session, job.id)
    row = await session.scalar(select(ImportedFile))
    assert row.status == ImportedFileStatus.MATCHED, row.diagnostics
    saved = await _execute(session, service, job.id, row)
    assert row.status == ImportedFileStatus.IMPORTED, row.error_message
    assert f"Omnibus {tag} 02" in saved.file_name, saved.file_name
    assert saved.naming_snapshot["publication"]["binding"] == binding
    assert saved.naming_snapshot["publication"]["volume_number"] == 2
    assert not saved.naming_snapshot["publication"]["reviewed"]
    assert issue.issue_type == IssueType.OMNIBUS and issue.issue_number == 1
    assert path.read_bytes() == original
    facts = await classification(session, series, issue.id)
    assert facts.binding == binding and facts.volume_number == 2
    assert "omnibus" in facts.edition_types
    assert facts.sources["binding"] == "import"
    from pullbox.utilities.preview_builders import build_mass_rename_preview
    from pullbox.utilities.schemas import MassRenamePreviewRequest

    preview = await build_mass_rename_preview(
        MassRenamePreviewRequest(target="files", scope="manual", file_paths=[saved.file_path]),
        session=session,
    )
    assert preview.items[0].proposed_name == saved.file_name
    from pullbox.services.import_edition_review import library_editions

    choice = (await library_editions(session, [issue]))[issue.id]
    assert choice.owned and any(
        line.source == "Owned copy" and line.description for line in choice.lines
    )
    # A second scan must not mistake the other binding for this owned copy.
    other = "HC" if tag == "TPB" else "TPB"
    other_path = tmp_path / other / f"Harbor Lights (2024) Omnibus {other} Book 2.cbz"
    _archive(other_path, number="1")
    retry = await service.create_job(
        session,
        ImportJobCreate(
            source_path=str(other_path.parent),
            source_type="filesystem",
            target_library_root_id=root.id,
        ),
    )
    await service.start_scan(session, retry.id)
    incoming = await session.scalar(
        select(ImportedFile).where(ImportedFile.import_job_id == retry.id)
    )
    assert incoming.status == ImportedFileStatus.NO_MATCH
    assert incoming.diagnostics["conflict_type"] == "edition_binding_conflict"


async def test_rescan_cannot_assign_paperback_to_hardcover(db_session, tmp_path):
    session = db_session
    root, series, issue = await _setup(session, tmp_path, number="1")
    series.path = str(tmp_path / "library" / "Harbor Lights")
    issue.issue_type = IssueType.HC
    root.allow_referenced_registrations = True
    await session.commit()
    path = Path(series.path) / "Harbor Lights (2024) TPB 01.cbz"
    _archive(path, number="1")
    os.utime(path, (time.time() - 90,) * 2)
    context = await SeriesRescanExecutor().build_job_context(session, {"series_id": series.id})
    (item,) = plan_series_rescan(context)
    assert item["outcome"] == "review" and "paperback" in item["reason"].lower(), item

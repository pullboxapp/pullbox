"""Recovery completes retained metadata, not a second acquisition."""

import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select

from pullbox.config import get_settings
from pullbox.core.exceptions import JobCancelledError
from pullbox.models import Issue, LibraryFile
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.models.pending_match import PendingMatch
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.direct_artifact_quarantine import DirectArtifactValidationError
from pullbox.services.direct_metadata_recovery import (
    prepare_direct_metadata_recovery,
    run_direct_metadata_recovery,
)
from pullbox.services.intervention_service import InterventionService
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    direct_artifact,
    execute,
    no_global_sync,  # noqa: F401
    paired_download_setting,  # noqa: F401
)
from tests.unit.test_nonzip_metadata_writing import nonzip_archive


async def _partial_case(factory, tmp_path):
    attempt_id, artifact_id, issue_id, source = await direct_artifact(factory, tmp_path)
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"story pages")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Number>50-X (B Story)</Number></ComicInfo>")
    assert (
        await execute(factory, tmp_path, attempt_id, artifact_id)
    ).state is DirectAcquisitionState.INTERVENTION
    async with factory() as session:
        pending = await session.scalar(select(PendingMatch))
        return pending.id, attempt_id, issue_id, source


@pytest.mark.usefixtures("paired_download_setting")
async def test_embedded_partial_preview_returns_replacement_actions_and_blocks_write(
    identity_probe_db, tmp_path
):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from pullbox.api.v1 import intervention_metadata

    _, factory, _ = identity_probe_db
    pending_id, _, issue_id, source = await _partial_case(factory, tmp_path)
    before = source.read_bytes()
    async with factory() as session:
        preview = await intervention_metadata.preview(pending_id, session, SimpleNamespace())
        assert preview.replacement_required is True
        assert preview.issue_id == issue_id and not preview.ready
        with pytest.raises(HTTPException) as error:
            await intervention_metadata.write(
                pending_id,
                intervention_metadata.RecoveryApproval(review_key="a" * 64),
                session,
                SimpleNamespace(),
            )
        assert error.value.status_code == 409
    async with factory() as session:
        pending = await session.get(PendingMatch, pending_id)
        assert pending.status == "pending"
        assert pending.match_details["metadata_failure_code"] == "partial_issue"
    assert source.read_bytes() == before


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize(
    "issue_status", [IssueStatus.OWNED, IssueStatus.DOWNLOADING, IssueStatus.SKIPPED]
)
async def test_dismissing_incomplete_recovery_preserves_files_and_does_not_blocklist(
    identity_probe_db, tmp_path, issue_status
):
    from pullbox.models.blocklist import BlocklistEntry

    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, source = await _partial_case(factory, tmp_path)
    before = source.read_bytes()
    async with factory() as session:
        file = await session.scalar(select(LibraryFile))
        path = Path(file.file_path)
        copy = path.read_bytes()
        issue = await session.get(Issue, issue_id)
        issue.status = issue_status
        if issue_status is IssueStatus.SKIPPED:
            await session.delete(file)
        await session.commit()
        assert await InterventionService().reject_match(session, pending_id) is False
        await session.commit()
        pending = await session.get(PendingMatch, pending_id)
        assert pending.status == "rejected"
        assert pending.match_details["resolution_reason"] == "incomplete_copy_dismissed"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state is DirectAcquisitionState.FAILED
        assert (await session.get(Issue, issue_id)).status is issue_status
        history = await session.scalar(select(DownloadHistory))
        assert history.state is DownloadState.FAILED
        await _assert_recovery_notifications_quiet(session, history.id)
        assert await session.scalar(select(func.count()).select_from(BlocklistEntry)) == 0
    assert source.read_bytes() == before and path.read_bytes() == copy


async def _assert_recovery_notifications_quiet(session, history_id):
    from pullbox.models.operation_progress import (
        OperationProgress,
        OperationProgressType,
        OperationProgressVisibility,
    )

    operations = list(
        await session.scalars(
            select(OperationProgress).where(
                OperationProgress.operation_key == str(history_id),
                OperationProgress.operation_type.in_(
                    [
                        OperationProgressType.DOWNLOAD,
                        OperationProgressType.POST_PROCESSING,
                    ]
                ),
            )
        )
    )
    assert len(operations) == 2
    assert all(not op.attention_required for op in operations)
    assert all(op.visibility is OperationProgressVisibility.QUIET for op in operations)


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("replacement", ["complete", "partial", "wrong_issue", "changed_source"])
async def test_partial_recovery_closes_only_after_verified_complete_replacement(
    identity_probe_db, tmp_path, replacement
):
    from pullbox.services.direct_metadata_recovery import reconcile_metadata_replacements
    from pullbox.services.issue_import_service import (
        execute_manual_issue_import,
        prepare_manual_issue_import,
    )

    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, source = await _partial_case(factory, tmp_path)
    original = source.read_bytes()
    if replacement in {"complete", "changed_source"}:
        complete = tmp_path / "complete.cbz"
        with ZipFile(complete, "w") as archive:
            archive.writestr("page.jpg", b"complete issue pages")
        async with factory() as session:
            prepared = await prepare_manual_issue_import(
                session, issue_id=issue_id, file_path=str(complete), move_to_library=True
            )
            await execute_manual_issue_import(session, prepared)
            await session.commit()
        if replacement == "changed_source":
            source.write_bytes(b"different retained download")
    elif replacement == "wrong_issue":
        async with factory() as session:
            file = await session.scalar(select(LibraryFile))
            with ZipFile(file.file_path, "w") as archive:
                archive.writestr("page.jpg", b"other issue")
                archive.writestr("ComicInfo.xml", "<ComicInfo><Number>51</Number></ComicInfo>")
    async with factory() as session:
        file = await session.scalar(select(LibraryFile))
        path = Path(file.file_path)
        before = path.read_bytes(), path.stat().st_mtime_ns
        await session.commit()
        await reconcile_metadata_replacements(session, issue_id)
        await reconcile_metadata_replacements(session, issue_id)
    async with factory() as session:
        pending = await session.get(PendingMatch, pending_id)
        assert pending.status == ("approved" if replacement == "complete" else "pending")
        if replacement == "complete":
            assert pending.match_details["resolution_reason"] == "metadata_superseded"
            assert (
                await session.get(DirectAcquisitionAttempt, attempt_id)
            ).state is DirectAcquisitionState.FAILED
            history = await session.scalar(select(DownloadHistory))
            await _assert_recovery_notifications_quiet(session, history.id)
        assert (await session.scalar(select(DownloadHistory))).state is DownloadState.FAILED
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    if replacement != "changed_source":
        assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("entrypoint", ["api", "background", "direct"])
async def test_successful_replacement_entrypoints_retire_partial_recovery(
    identity_probe_db, tmp_path, monkeypatch, entrypoint
):
    from types import SimpleNamespace

    from pullbox.api.v1.issues import import_file_for_issue
    from pullbox.models.direct_acquisition import DirectArtifactState
    from pullbox.schemas.issue import ManualFileImportRequest
    from pullbox.services.direct_artifact_quarantine import DirectArtifactQuarantine
    from pullbox.tasks import issue_import_task
    from tests.unit.test_direct_acquisition_executor import _attempt

    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, source = await _partial_case(factory, tmp_path)
    original = source.read_bytes()
    complete = tmp_path / "complete.cbz"
    with ZipFile(complete, "w") as archive:
        archive.writestr("page.jpg", b"complete issue pages")
    if entrypoint == "api":
        async with factory() as session:
            response = await import_file_for_issue(
                issue_id,
                ManualFileImportRequest(file_path=str(complete)),
                SimpleNamespace(),
                session,
            )
            assert response.issue_id == issue_id
    elif entrypoint == "background":
        monkeypatch.setattr(issue_import_task, "_issue_import_states", {})
        monkeypatch.setattr(issue_import_task, "_issue_import_cancel_requests", set())
        monkeypatch.setattr(issue_import_task, "get_session_factory", lambda: factory)
        monkeypatch.setattr(issue_import_task, "_queue_issue_import_progress", AsyncMock())
        await issue_import_task._run_issue_import(issue_id, {"file_path": str(complete)})
        assert issue_import_task.get_issue_import_progress_state(issue_id).state == "completed"
    else:
        async with factory() as session:
            replacement = _attempt()
            replacement.request_key = "complete-replacement"
            replacement.issue_id = issue_id
            replacement.candidate_snapshot = {
                **replacement.candidate_snapshot,
                "display_title": "Canonical series 050-X (1992)",
            }
            replacement.replace_existing_file = True
            replacement.state = DirectAcquisitionState.POST_PROCESSING
            artifact = replacement.artifact_attempts[0]
            artifact.state = DirectArtifactState.VALIDATING
            session.add(replacement)
            await session.commit()
            workspace = DirectArtifactQuarantine(tmp_path / "quarantine").prepare(
                acquisition_id=replacement.id, artifact_id=artifact.id
            )
            target = workspace.directory / f"artifact-{artifact.id}.cbz"
            target.write_bytes(complete.read_bytes())
            artifact.quarantine_path = str(target)
            await session.commit()
            replacement_id, artifact_id = replacement.id, artifact.id
        result = await execute(factory, tmp_path, replacement_id, artifact_id)
        assert result.state is DirectAcquisitionState.COMPLETED
    async with factory() as session:
        pending = await session.get(PendingMatch, pending_id)
        assert pending.status == "approved"
        assert pending.match_details["resolution_reason"] == "metadata_superseded"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state is DirectAcquisitionState.FAILED
        history = await session.scalar(
            select(DownloadHistory).where(DownloadHistory.external_id == f"direct:{attempt_id}")
        )
        assert history.state is DownloadState.FAILED and history.imported_at is None
        file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue_id))
        with ZipFile(file.file_path) as archive:
            assert archive.read("page.jpg") == b"complete issue pages"
    assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("remounted", [False, True])
async def test_story_only_retained_copy_cannot_be_completed_as_full_issue(
    identity_probe_db, tmp_path, remounted
):
    _, factory, _ = identity_probe_db
    attempt_id, artifact_id, _issue_id, source = await direct_artifact(
        factory, tmp_path, conflict=True
    )
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"story pages")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Number>50-X (B Story)</Number></ComicInfo>")
    original = source.read_bytes()
    assert (
        await execute(factory, tmp_path, attempt_id, artifact_id)
    ).state is DirectAcquisitionState.INTERVENTION
    if remounted:
        await _remounted_marker(factory, attempt_id)
    async with factory() as session:
        pending = await session.scalar(select(PendingMatch))
        file = await session.scalar(select(LibraryFile))
        copied_bytes = Path(file.file_path).read_bytes()
        with pytest.raises(ArchiveMetadataBindingError) as caught:
            await prepare_direct_metadata_recovery(session, pending.id)
        assert caught.value.code == "partial_issue"
        assert (await session.get(PendingMatch, pending.id)).status == "pending"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state is DirectAcquisitionState.INTERVENTION
        assert (await session.scalar(select(DownloadHistory))).state is DownloadState.FAILED
        assert Path(file.file_path).read_bytes() == copied_bytes
    assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize(
    "suffix,remove_copy", [(".cbz", False), (".cb7", False), (".cbz", True), (".cb7", True)]
)
@pytest.mark.parametrize("rating", ["Unknown", "Mature"])
async def test_shared_xml_choices_complete_recovery_without_reacquisition(
    identity_probe_db, tmp_path, suffix, remove_copy, rating
):
    _, factory, _ = identity_probe_db
    attempt_id, artifact_id, issue_id, source = await direct_artifact(
        factory, tmp_path, conflict=True, suffix=suffix
    )
    members = [
        ("page.jpg", b"page bytes"),
        (
            "ComicInfo.xml",
            b"<ComicInfo><Number>50-X</Number><Count>4</Count>"
            b"<AgeRating>Teen</AgeRating><Tags>Original tag</Tags></ComicInfo>",
        ),
        (
            "MetronInfo.xml",
            (
                "<MetronInfo><Series><Name>Canonical series</Name></Series>"
                f"<Number>50-X</Number><AgeRating>{rating}</AgeRating>"
                "<Tags><Tag>Alternate tag</Tag></Tags></MetronInfo>"
            ).encode(),
        ),
    ]
    if suffix == ".cbz":
        with ZipFile(source, "w") as archive:
            for name, value in members:
                archive.writestr(name, value)
    else:
        source.unlink()
        nonzip_archive(source, members)
    assert (
        await execute(factory, tmp_path, attempt_id, artifact_id)
    ).state is DirectAcquisitionState.INTERVENTION
    async with factory.begin() as session:
        pending = await session.scalar(select(PendingMatch))
        pending_id = pending.id
        file = await session.scalar(select(LibraryFile))
        copy = Path(file.file_path)
        if remove_copy:
            copy.unlink()
            await session.delete(file)
            (await session.get(Issue, issue_id)).status = IssueStatus.WANTED
    original = source.read_bytes()
    async with factory() as session:
        preview = (await prepare_direct_metadata_recovery(session, pending_id)).preview
        expected = {"series.issue_count", "xml.Tags"}
        if rating != "Unknown":
            expected.add("xml.AgeRating")
        assert {c.key for c in preview.conflicts} == expected
        choices = {
            c.key: "ComicInfo.xml" if c.key.startswith("xml.") else "library"
            for c in preview.conflicts
        }
        approved = await prepare_direct_metadata_recovery(session, pending_id, choices=choices)
        assert approved.preview.ready
        with pytest.raises(ArchiveMetadataRenderError, match="invalid_choice"):
            await prepare_direct_metadata_recovery(
                session, pending_id, choices={**choices, "xml.Tags": "library"}
            )
    changed_choices = {**choices, "xml.Tags": "MetronInfo.xml"}
    with pytest.raises(ValueError, match="changed"):
        await run_direct_metadata_recovery(
            factory,
            pending_id,
            approved.preview.review_key,
            uuid4(),
            choices=changed_choices,
            limit=10 * 1024**2,
            check_control=AsyncMock(),
            progress=AsyncMock(),
        )
    assert source.read_bytes() == original
    await run_direct_metadata_recovery(
        factory,
        pending_id,
        approved.preview.review_key,
        uuid4(),
        choices=choices,
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        file = await session.scalar(select(LibraryFile))
        with ZipFile(file.file_path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("AgeRating") == mi.findtext("AgeRating") == "Teen"
            assert ci.findtext("Tags") == mi.findtext("Tags/Tag") == "Original tag"
            assert archive.read("page.jpg") == b"page bytes"
        assert (await session.get(PendingMatch, pending_id)).status == "approved"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state is DirectAcquisitionState.COMPLETED
        assert (await session.scalar(select(DownloadHistory))).state is DownloadState.IMPORTED
        assert await session.scalar(select(func.count()).select_from(DirectAcquisitionAttempt)) == 1
    assert source.read_bytes() == original


async def _review_case(factory, tmp_path, *, suffix=".cbz", remove_copy=False):
    attempt_id, artifact_id, issue_id, source = await direct_artifact(
        factory, tmp_path, conflict=True, suffix=suffix
    )
    assert (
        await execute(factory, tmp_path, attempt_id, artifact_id)
    ).state is DirectAcquisitionState.INTERVENTION
    async with factory.begin() as session:
        pending = await session.scalar(select(PendingMatch))
        file = await session.scalar(select(LibraryFile))
        if remove_copy:
            Path(file.file_path).unlink()
            await session.delete(file)
            issue = await session.get(Issue, issue_id)
            issue.status = IssueStatus.WANTED
        return pending.id, attempt_id, issue_id, source


@pytest.mark.usefixtures("paired_download_setting")
async def test_expiry_keeps_retained_direct_metadata_review_usable(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    pending_id, attempt_id, _, source = await _review_case(factory, tmp_path)
    original = source.read_bytes()
    async with factory.begin() as session:
        pending = await session.get(PendingMatch, pending_id)
        pending.created_at = datetime.now(UTC) - timedelta(days=11)
        await session.flush()
        assert await InterventionService().expire_stale(session, max_age_days=10) == 0
    async with factory() as session:
        review = await prepare_direct_metadata_recovery(session, pending_id)
        assert review.owner.attempt_id == attempt_id
        assert review.preview.conflicts
    assert source.read_bytes() == original


async def _remounted_marker(factory, attempt_id, *, legacy=False):
    async with factory.begin() as session:
        attempt = await session.get(DirectAcquisitionAttempt, attempt_id)
        snapshot = dict(attempt.plan_snapshot)
        marker = dict(snapshot["paired_metadata_copy"])
        for kind in ("source", "copy"):
            signature = dict(marker[f"{kind}_signature"])
            signature["device"] += 1
            marker[f"{kind}_signature"] = signature
            if legacy:
                marker.pop(f"{kind}_sha256", None)
        attempt.plan_snapshot = {**snapshot, "paired_metadata_copy": marker}


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("seed_proof", [False, True])
@pytest.mark.parametrize("remove_copy", [False, True])
async def test_remounted_recovery_uses_saved_content_proof_without_reacquisition(
    identity_probe_db, tmp_path, seed_proof, remove_copy
):
    _, factory, _ = identity_probe_db
    pending_id, attempt_id, _issue_id, source = await _review_case(
        factory, tmp_path, remove_copy=remove_copy
    )
    original = source.read_bytes()
    if seed_proof:
        async with factory.begin() as session:
            attempt = await session.get(DirectAcquisitionAttempt, attempt_id)
            snapshot = dict(attempt.plan_snapshot)
            digest = hashlib.sha256(original).hexdigest()
            attempt.plan_snapshot = {
                **snapshot,
                "paired_metadata_copy": {
                    **snapshot["paired_metadata_copy"],
                    "source_sha256": digest,
                    "copy_sha256": digest,
                },
            }
    async with factory() as session:
        marker = (await session.get(DirectAcquisitionAttempt, attempt_id)).plan_snapshot[
            "paired_metadata_copy"
        ]
        assert marker.get("source_sha256") == hashlib.sha256(original).hexdigest()
        assert marker.get("copy_sha256") == hashlib.sha256(original).hexdigest()
    await _remounted_marker(factory, attempt_id)
    choices = {"series.issue_count": "library"}
    async with factory() as session:
        prepared = await prepare_direct_metadata_recovery(session, pending_id, choices=choices)
        assert prepared.preview.ready and not prepared.preview.superseded
    await run_direct_metadata_recovery(
        factory,
        pending_id,
        prepared.preview.review_key,
        uuid4(),
        choices=choices,
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        assert (await session.get(PendingMatch, pending_id)).status == "approved"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state == DirectAcquisitionState.COMPLETED
        assert (await session.scalar(select(DownloadHistory))).state == DownloadState.IMPORTED
        assert await session.scalar(select(func.count()).select_from(DirectAcquisitionAttempt)) == 1
    assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("change", ["bytes", "inode", "mtime", "symlink", "legacy", "digest"])
async def test_remounted_recovery_rejects_unproven_or_changed_source(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    pending_id, attempt_id, _issue_id, source = await _review_case(factory, tmp_path)
    await _remounted_marker(factory, attempt_id, legacy=change == "legacy")
    stat = source.stat()
    original = source.read_bytes()
    if change == "bytes":
        source.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "inode":
        replacement = source.with_suffix(".replacement")
        replacement.write_bytes(original)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(source)
    elif change == "mtime":
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    elif change == "symlink":
        replacement = source.with_suffix(".replacement")
        source.rename(replacement)
        source.symlink_to(replacement)
    elif change == "digest":
        async with factory.begin() as session:
            attempt = await session.get(DirectAcquisitionAttempt, attempt_id)
            snapshot = dict(attempt.plan_snapshot)
            attempt.plan_snapshot = {
                **snapshot,
                "paired_metadata_copy": {
                    **snapshot["paired_metadata_copy"],
                    "source_sha256": "0" * 64,
                },
            }
    async with factory() as session:
        file = await session.scalar(select(LibraryFile))
        copied = Path(file.file_path).read_bytes()
        with pytest.raises(ValueError):
            await prepare_direct_metadata_recovery(session, pending_id)
        assert Path(file.file_path).read_bytes() == copied
        assert (await session.get(PendingMatch, pending_id)).status == "pending"
        assert (await session.scalar(select(DownloadHistory))).state == DownloadState.FAILED


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize(
    "suffix,remove_copy",
    [(".cbz", False), (".cb7", False), (".cbz", True), (".cb7", True), (".cbr", True)],
)
async def test_review_reuses_copy_or_restores_retained_download(
    identity_probe_db, tmp_path, suffix, remove_copy
):
    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, source = await _review_case(
        factory, tmp_path, suffix=suffix, remove_copy=remove_copy
    )
    original = source.read_bytes()
    async with factory() as session:
        prepared = await prepare_direct_metadata_recovery(
            session, pending_id, offer_field_repair=True
        )
        assert prepared is not None, "Recovery has no retained-file metadata review"
        assert prepared.preview.editor_available is (remove_copy or suffix == ".cbz")
        assert not prepared.preview.editor_fields
        if not prepared.preview.editor_available:
            with pytest.raises(ValueError, match="original managed CBZ"):
                await prepare_direct_metadata_recovery(
                    session, pending_id, editor=IssueMetadataEditorReview()
                )
        assert not prepared.preview.ready
        assert prepared.preview.restores_copy is remove_copy
        assert prepared.preview.conflicts[0].key == "series.issue_count"
        prepared = await prepare_direct_metadata_recovery(
            session, pending_id, choices={"series.issue_count": "library"}
        )
    assert prepared.preview.ready
    operation = uuid4()
    progress = AsyncMock()
    await run_direct_metadata_recovery(
        factory,
        pending_id,
        prepared.preview.review_key,
        operation,
        choices={"series.issue_count": "library"},
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=progress,
    )
    assert progress.await_count > 0
    async with factory() as session:
        attempt = await session.get(DirectAcquisitionAttempt, attempt_id)
        pending = await session.get(PendingMatch, pending_id)
        history = await session.scalar(select(DownloadHistory))
        file = await session.scalar(select(LibraryFile))
        assert attempt.state is DirectAcquisitionState.COMPLETED
        assert history.state is DownloadState.IMPORTED and history.imported_at
        assert pending.status == "approved"
        assert pending.match_details["resolution_reason"] == "metadata_completed"
        assert await session.scalar(select(func.count()).select_from(DirectAcquisitionAttempt)) == 1
        assert await session.scalar(select(func.count()).select_from(DownloadHistory)) == 1
        assert (await session.get(Issue, issue_id)).status is IssueStatus.OWNED
        with ZipFile(file.file_path) as archive:
            assert "ComicInfo.xml" in archive.namelist()
            assert "MetronInfo.xml" in archive.namelist()
            assert archive.read("page.jpg") == b"page bytes"
        written = Path(file.file_path).read_bytes()
    assert source.read_bytes() == original
    await run_direct_metadata_recovery(
        factory,
        pending_id,
        prepared.preview.review_key,
        operation,
        choices={"series.issue_count": "library"},
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        assert Path((await session.scalar(select(LibraryFile))).file_path).read_bytes() == written


@pytest.mark.usefixtures("paired_download_setting")
async def test_recovery_reset_commits_only_with_resolution(
    identity_probe_db, tmp_path, monkeypatch
):
    from pullbox.services import direct_metadata_recovery as recovery
    from pullbox.services.direct_metadata_file_proof import capture_file_proof, proof_identity
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata

    _, factory, _ = identity_probe_db
    pending, attempt_id, issue_id, source = await _review_case(factory, tmp_path)
    original_source = source.read_bytes()
    title = IssueMetadataEditorReview.model_validate(
        {"edits": {"title": {"source": "custom", "value": "Reviewed"}}}
    )
    choices = {"series.issue_count": "library"}
    async with factory() as session:
        plan = await prepare_file_metadata(session, issue_id, choices=choices, editor=title)
    await write_file_metadata(
        factory,
        issue_id,
        plan.preview.review_key,
        uuid4(),
        limit=10**6,
        editor=title,
        choices=choices,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    # Model an acquisition whose recorded managed copy already contains this manual value.
    async with factory.begin() as session:
        path = Path((await session.scalar(select(LibraryFile))).file_path)
        proof = capture_file_proof(path)
        attempt = await session.get(DirectAcquisitionAttempt, attempt_id)
        snapshot = attempt.plan_snapshot
        attempt.plan_snapshot = {
            **snapshot,
            "paired_metadata_copy": {
                **snapshot["paired_metadata_copy"],
                "copy_signature": proof_identity(proof),
                "copy_sha256": proof["sha256"],
            },
        }
    reset = IssueMetadataEditorReview.model_validate({"edits": {"title": {"source": "reset"}}})
    async with factory() as session:
        reviewed = await prepare_direct_metadata_recovery(session, pending, editor=reset)
        assert (
            reviewed.preview.ready
            and reviewed.preview.unchanged
            and reviewed.preview.editor_changed
        )
    operation = uuid4()

    async def finish():
        return await run_direct_metadata_recovery(
            factory,
            pending,
            reviewed.preview.review_key,
            operation,
            choices={},
            editor=reset,
            limit=10**6,
            check_control=AsyncMock(),
            progress=AsyncMock(),
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            recovery, "_complete", AsyncMock(side_effect=RuntimeError("Lost acknowledgement"))
        )
        with pytest.raises(RuntimeError, match="Lost acknowledgement"):
            await finish()
    async with factory() as session:
        assert (await session.get(PendingMatch, pending)).status == "pending"
        assert (
            await prepare_direct_metadata_recovery(session, pending, editor=reset)
        ).preview.review_key == reviewed.preview.review_key
    assert await finish() == "override_released"
    assert await finish() == "already_completed"
    assert proof == capture_file_proof(path)
    assert source.read_bytes() == original_source
    async with factory() as session:
        assert (await session.get(PendingMatch, pending)).status == "approved"
        fields = (
            await prepare_file_metadata(session, issue_id, editor=IssueMetadataEditorReview())
        ).preview.editor_fields
        assert not next(f for f in fields if f.key == "issue.title").overridden


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("remove_copy", [False, True])
async def test_recovery_opens_field_editor_for_unselectable_rating(
    identity_probe_db, tmp_path, remove_copy
):
    _, factory, _ = identity_probe_db
    attempt, artifact, issue_id, source = await direct_artifact(factory, tmp_path)
    with ZipFile(source, "w") as z:
        z.writestr("page.jpg", b"page bytes")
        z.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Number>50-X</Number><AgeRating>PG</AgeRating></ComicInfo>",
        )
    original = source.read_bytes()
    assert (
        await execute(factory, tmp_path, attempt, artifact)
    ).state is DirectAcquisitionState.INTERVENTION
    async with factory.begin() as session:
        pending = (await session.scalar(select(PendingMatch))).id
        file = await session.scalar(select(LibraryFile))
        path = Path(file.file_path)
        if remove_copy:
            path.unlink()
            await session.delete(file)
            (await session.get(Issue, issue_id)).status = IssueStatus.WANTED
    async with factory() as session:
        result = await prepare_direct_metadata_recovery(session, pending, offer_field_repair=True)
        assert not result.preview.ready
        rating = next(
            (f for f in result.preview.editor_fields if f.key == "issue.age_rating"), None
        )
        assert rating is not None and rating.editable and rating.differs and not rating.selected
        assert "Teen" in rating.allowed_values and "PG" not in rating.allowed_values
        assert any(o.value == "PG" and not o.selectable for o in rating.options)
        edit = IssueMetadataEditorReview.model_validate(
            {"edits": {"age_rating": {"source": "custom", "value": "Teen"}}}
        )
        result = await prepare_direct_metadata_recovery(session, pending, editor=edit)
        assert result.preview.ready
        assert (await session.get(PendingMatch, pending)).status == "pending"
    assert source.read_bytes() == original
    if remove_copy:
        assert not path.exists()
    else:
        assert path.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
async def test_recovery_offers_editor_for_an_unrenderable_arc_list(identity_probe_db, tmp_path):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from pullbox.api.v1 import intervention_metadata as api

    _, factory, _ = identity_probe_db
    attempt, artifact, _, source = await direct_artifact(factory, tmp_path)
    with ZipFile(source, "w") as z:
        z.writestr("page.jpg", b"page bytes")
        z.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Number>50-X</Number><StoryArc>A, B</StoryArc>"
            "<StoryArcNumber>2</StoryArcNumber><Notes>Retained scan [CVDB123]</Notes>"
            "<CommunityRating>0</CommunityRating>"
            "<ScanInformation>A scan</ScanInformation><Manga>YesAndRightToLeft</Manga>"
            "<MainCharacterOrTeam>Robin</MainCharacterOrTeam><AlternateNumber>02-x</AlternateNumber></ComicInfo>",
        )
    before = source.read_bytes()
    assert (
        await execute(factory, tmp_path, attempt, artifact)
    ).state is DirectAcquisitionState.INTERVENTION
    async with factory() as session:
        pending = (await session.scalar(select(PendingMatch))).id
        with pytest.raises(HTTPException):
            await api.preview(pending, session, SimpleNamespace())
        review = api.RecoveryReview.model_validate({"offer_field_repair": True})
        result = await api.preview(pending, session, SimpleNamespace(), review)
        assert not result.ready and result.editor_available
        assert any(f.key == "issue.story_arcs" for f in result.editor_fields)
        assert (await session.get(PendingMatch, pending)).status == "pending"
        correction = IssueMetadataEditorReview.model_validate(
            {
                "edits": {
                    "notes": {"source": "ComicInfo.xml"},
                    "community_rating": {"source": "ComicInfo.xml"},
                    "scan_information": {"source": "ComicInfo.xml"},
                    "manga": {"source": "ComicInfo.xml"},
                    "main_character_or_team": {"source": "ComicInfo.xml"},
                    "alternate_number": {"source": "ComicInfo.xml"},
                    "manga_volume": {"source": "custom", "value": "001.5"},
                    "reprints": {"source": "custom", "value": "Collected, Issue 01"},
                    "story_titles": {"source": "custom", "value": "The lead feature"},
                    "prices": {"source": "custom", "value": [{"country": "CA", "amount": "0"}]},
                    "upc": {"source": "custom", "value": "036000291452-00311"},
                    "gtin": {"source": "upc"},
                    "web_links": {
                        "source": "custom",
                        "value": [{"url": "https://publisher.example/book"}],
                    },
                    "universes": {
                        "source": "custom",
                        "value": [{"name": "Earth", "designation": "Earth-2"}],
                    },
                    "story_arcs": {
                        "source": "custom",
                        "value": [{"name": "A", "position": None}, {"name": "B", "position": 2}],
                    },
                }
            }
        )
        approved = await prepare_direct_metadata_recovery(session, pending, editor=correction)
        assert approved.preview.ready
    await run_direct_metadata_recovery(
        factory,
        pending,
        approved.preview.review_key,
        uuid4(),
        choices={},
        editor=correction,
        limit=10**6,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        assert (await session.get(PendingMatch, pending)).status == "approved"
        with ZipFile((await session.scalar(select(LibraryFile))).file_path) as archive:
            arcs = ET.fromstring(archive.read("MetronInfo.xml")).findall("Arcs/Arc")
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext(
                    "CommunityRating/AverageRating"
                )
                == "0"
            )
            assert "[CVDB123]" in ET.fromstring(archive.read("ComicInfo.xml")).findtext("Notes")
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("ScanInformation") == "A scan"
            )
            assert ET.fromstring(archive.read("MetronInfo.xml")).find("ScanInformation") is None
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("Manga")
                == "YesAndRightToLeft"
            )
            assert ET.fromstring(archive.read("MetronInfo.xml")).findtext("MangaVolume") == "001.5"
            assert ET.fromstring(archive.read("ComicInfo.xml")).find("MangaVolume") is None
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Reprints/Reprint")
                == "Collected, Issue 01"
            )
            assert ET.fromstring(archive.read("ComicInfo.xml")).find("Reprints") is None
            universe = ET.fromstring(archive.read("MetronInfo.xml")).find("Universes/Universe")
            price = ET.fromstring(archive.read("MetronInfo.xml")).find("Prices/Price")
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("Web")
                == "https://publisher.example/book"
            )
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("URLs/URL")
                == "https://publisher.example/book"
            )
            assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("GTIN") == "036000291452"
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("GTIN/UPC")
                == "036000291452-00311"
            )
            assert (price.get("country"), price.text) == ("CA", "0.00")
            assert ET.fromstring(archive.read("ComicInfo.xml")).find("Prices") is None
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Stories/Story")
                == "The lead feature"
            )
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") != "The lead feature"
            )
            assert (
                universe.findtext("Name"),
                universe.findtext("Designation"),
                universe.get("id"),
            ) == ("Earth", "Earth-2", None)
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("MainCharacterOrTeam")
                == "Robin"
            )
            assert ET.fromstring(archive.read("MetronInfo.xml")).find("Characters") is None
            assert (
                ET.fromstring(archive.read("ComicInfo.xml")).findtext("AlternateNumber") == "02-x"
            )
            assert ET.fromstring(archive.read("MetronInfo.xml")).find("AlternativeNumber") is None
            assert (
                ET.fromstring(archive.read("MetronInfo.xml")).findtext("Notes") == "Retained scan"
            )
            assert [(a.findtext("Name"), a.findtext("Number")) for a in arcs] == [
                ("A", None),
                ("B", "2"),
            ]
    assert source.read_bytes() == before


@pytest.mark.usefixtures("paired_download_setting")
async def test_generic_route_retry_never_redownloads_metadata_failure(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    pending_id, _, _, _ = await _review_case(factory, tmp_path)
    planner = AsyncMock(side_effect=AssertionError("Metadata recovery attempted network planning"))
    async with factory() as session:
        with pytest.raises(ValueError, match="metadata"):
            await InterventionService(direct_planner=planner).retry_direct_recovery(
                session, pending_id
            )
    planner.assert_not_called()

    runner = AsyncMock()
    async with factory() as session:
        with pytest.raises(DirectArtifactValidationError, match="metadata"):
            await InterventionService(direct_runner_getter=lambda: runner).approve_match(
                session, pending_id
            )
    runner.dispatch.assert_not_awaited()


@pytest.mark.usefixtures("paired_download_setting")
async def test_metadata_recovery_runs_in_existing_utility_queue(identity_probe_db, tmp_path):
    from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
    from pullbox.utilities.job_queue import JobQueueManager
    from pullbox.utilities.models import JobState, JobType, UtilityJob

    _, factory, _ = identity_probe_db
    pending_id, _, issue_id, source = await _review_case(factory, tmp_path)
    original = source.read_bytes()
    choices = {"series.issue_count": "library"}
    async with factory() as session:
        prepared = await prepare_direct_metadata_recovery(session, pending_id, choices=choices)
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    async with factory.begin() as session:
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            "Recover metadata",
            {
                "issue_id": issue_id,
                "review_key": prepared.preview.review_key,
                "choices": choices,
                "recovery_pending_id": pending_id,
            },
        )
        job_id = job.id
    await manager.dispatch_next()
    async with factory() as session:
        job = await session.get(UtilityJob, job_id)
        assert job.state == JobState.COMPLETED, job.error_message
        assert (await session.get(PendingMatch, pending_id)).status == "approved"
    assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("change", ["source", "metadata", "cancel", "reject"])
async def test_changed_recovery_or_cancel_preserves_both_copies(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    pending_id, _, issue_id, source = await _review_case(factory, tmp_path)
    async with factory() as session:
        prepared = await prepare_direct_metadata_recovery(
            session, pending_id, choices={"series.issue_count": "library"}
        )
        file = await session.scalar(select(LibraryFile))
        path = Path(file.file_path)
    if change == "source":
        source.touch()
    elif change == "metadata":
        async with factory.begin() as session:
            (await session.get(Issue, issue_id)).title = "Changed title"
    elif change == "reject":
        async with factory.begin() as session:
            (await session.get(PendingMatch, pending_id)).status = "rejected"
    originals = source.read_bytes(), path.read_bytes()
    control = (
        AsyncMock(side_effect=JobCancelledError("Cancelled")) if change == "cancel" else AsyncMock()
    )
    with pytest.raises((ValueError, JobCancelledError)):
        await run_direct_metadata_recovery(
            factory,
            pending_id,
            prepared.preview.review_key,
            uuid4(),
            choices={"series.issue_count": "library"},
            limit=10 * 1024**2,
            check_control=control,
            progress=AsyncMock(),
        )
    assert (source.read_bytes(), path.read_bytes()) == originals
    async with factory() as session:
        assert (await session.scalar(select(DownloadHistory))).state == DownloadState.FAILED


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("edit", [False, True], ids=["legacy", "field-editor"])
async def test_recovery_api_previews_approval_and_deduplicates_admission(
    identity_probe_db, tmp_path, monkeypatch, edit
):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from pullbox.api.deps import get_db_dep, require_interactive_auth
    from pullbox.api.v1.router import v1_router
    from pullbox.utilities import router as utilities_router
    from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
    from pullbox.utilities.job_queue import JobQueueManager
    from pullbox.utilities.models import JobType, UtilityJob

    _, factory, _ = identity_probe_db
    pending_id, _, issue_id, source = await _review_case(factory, tmp_path)
    original = source.read_bytes()
    app = FastAPI()
    app.include_router(v1_router)

    async def db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db_dep] = db
    app.dependency_overrides[require_interactive_auth] = lambda: SimpleNamespace(
        username="operator"
    )
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    monkeypatch.setattr(utilities_router, "_queue_manager", manager)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = f"/api/v1/intervention/{pending_id}/file-metadata"
        fields = (
            {"editor": {"edits": {"title": {"source": "custom", "value": "Reviewed"}}}}
            if edit
            else {}
        )
        preview = await client.post(url + "/preview", json=fields)
        assert preview.status_code == 200, preview.text
        assert preview.json()["ready"] is False
        if edit:
            assert any(
                f["key"] == "issue.title" and f["proposed"] == "Reviewed"
                for f in preview.json()["editor_fields"]
            )
        blocked = await client.post(
            url + "/write", json={"review_key": preview.json()["review_key"]}
        )
        assert blocked.status_code == 409
        choices = {"series.issue_count": "library"}
        preview = await client.post(url + "/preview", json={"choices": choices, **fields})
        assert preview.status_code == 200
        body = {"review_key": preview.json()["review_key"], "choices": choices, **fields}
        if edit:
            stale = await client.post(url + "/write", json={**body, "editor": {"edits": {}}})
            assert stale.status_code == 409
        # Keep dispatch queued so simultaneous/double clicks must reuse admission.
        from pullbox.api.v1 import intervention_metadata

        monkeypatch.setattr(intervention_metadata, "_get_manager", lambda: manager)
        monkeypatch.setattr(intervention_metadata, "_schedule_dispatch", lambda _: None)
        first = await client.post(url + "/write", json=body)
        second = await client.post(url + "/write", json=body)
        assert first.status_code == second.status_code == 202, (first.text, second.text)
        assert first.json()["job_id"] == second.json()["job_id"]
        job = await client.get(url + "/job")
        assert job.json()["job"]["id"] == first.json()["job_id"]
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(UtilityJob)) == 1
        assert (await session.get(PendingMatch, pending_id)).status == "pending"
    assert source.read_bytes() == original
    if edit:
        await manager.dispatch_next()
        async with factory() as session:
            file = await session.scalar(select(LibraryFile))
            assert (await session.get(PendingMatch, pending_id)).status == "approved"
            assert (await session.get(Issue, issue_id)).title == "Reviewed"
            assert (
                await session.scalar(select(func.count()).select_from(DirectAcquisitionAttempt))
                == 1
            )
            with ZipFile(file.file_path) as archive:
                assert ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title") == "Reviewed"
                assert b"Reviewed" in archive.read("MetronInfo.xml")
                assert archive.read("page.jpg") == b"page bytes"
        assert source.read_bytes() == original


@pytest.mark.usefixtures("paired_download_setting")
@pytest.mark.parametrize("suffix,edit", [(".cbz", False), (".cb7", False), (".cbz", True)])
@pytest.mark.parametrize("tamper", [False, True])
async def test_restart_settles_proven_write_and_recovery_together(
    identity_probe_db, tmp_path, monkeypatch, suffix, edit, tamper
):
    from pullbox.services import direct_metadata_recovery as recovery
    from pullbox.services.issue_file_metadata_recovery import recover_file_metadata_jobs
    from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
    from pullbox.utilities.job_queue import JobQueueManager
    from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, _source = await _review_case(factory, tmp_path, suffix=suffix)
    # A valid issue summary can exceed the size of old source-choice-only job configs.
    editor = (
        IssueMetadataEditorReview.model_validate(
            {"edits": {"description": {"source": "custom", "value": "Reviewed. " * 7000}}}
        )
        if edit
        else None
    )
    async with factory() as session:
        prepared = await prepare_direct_metadata_recovery(
            session, pending_id, choices={"series.issue_count": "library"}, editor=editor
        )
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    async with factory.begin() as session:
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            "Recovery crash",
            {
                "issue_id": issue_id,
                "recovery_pending_id": pending_id,
                "review_key": prepared.preview.review_key,
                "choices": {"series.issue_count": "library"},
                **({"editor": editor.model_dump(mode="json")} if editor else {}),
            },
        )
        job_id = job.id
    with monkeypatch.context() as patch:
        lost_ack = AsyncMock(side_effect=RuntimeError("Lost acknowledgement"))
        patch.setattr(recovery, "_complete", lost_ack)
        await manager.dispatch_next()
    lost_ack.assert_awaited_once()
    async with factory.begin() as session:
        job = await session.get(UtilityJob, job_id)
        assert job.state == JobState.FAILED
        job.state = JobState.RUNNING
        item = await session.scalar(select(UtilityJobItem))
        item.state = ItemState.IN_PROGRESS
        file = await session.scalar(select(LibraryFile))
        path = Path(file.file_path)
        before = path.read_bytes(), path.stat().st_mtime_ns
    if tamper:
        with ZipFile(path, "a") as archive:
            archive.writestr("new-page.jpg", b"externally changed")
        before = path.read_bytes(), path.stat().st_mtime_ns
    await recover_file_metadata_jobs(factory)
    async with factory() as session:
        assert (await session.get(PendingMatch, pending_id)).status == (
            "pending" if tamper else "approved"
        )
        assert (await session.get(DirectAcquisitionAttempt, attempt_id)).state == (
            DirectAcquisitionState.INTERVENTION if tamper else DirectAcquisitionState.COMPLETED
        )
        assert (await session.get(UtilityJob, job_id)).state == (
            JobState.FAILED if tamper else JobState.COMPLETED
        )
        assert (await session.scalar(select(DownloadHistory))).state == (
            DownloadState.FAILED if tamper else DownloadState.IMPORTED
        )
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.usefixtures("paired_download_setting")
async def test_verified_replacement_retires_obsolete_recovery_without_claiming_transfer_succeeded(
    identity_probe_db, tmp_path
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata

    _, factory, _ = identity_probe_db
    pending_id, attempt_id, issue_id, source = await _review_case(factory, tmp_path)
    choices = {"series.issue_count": "library"}
    async with factory() as session:
        preview = await prepare_file_metadata(session, issue_id, choices=choices)
    await write_file_metadata(
        factory,
        issue_id,
        preview.preview.review_key,
        uuid4(),
        choices=choices,
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        replacement = await session.scalar(select(LibraryFile))
        path = Path(replacement.file_path)
        before = path.read_bytes(), path.stat().st_mtime_ns
        recovery = await prepare_direct_metadata_recovery(session, pending_id)
        assert not recovery.preview.editor_available
        with pytest.raises(ValueError, match=r"replacement|original managed"):
            await prepare_direct_metadata_recovery(
                session, pending_id, editor=IssueMetadataEditorReview()
            )
    assert recovery.preview.superseded and recovery.preview.unchanged
    await run_direct_metadata_recovery(
        factory,
        pending_id,
        recovery.preview.review_key,
        uuid4(),
        choices={},
        limit=10 * 1024**2,
        check_control=AsyncMock(),
        progress=AsyncMock(),
    )
    async with factory() as session:
        assert (await session.get(PendingMatch, pending_id)).match_details[
            "resolution_reason"
        ] == "metadata_superseded"
        assert (
            await session.get(DirectAcquisitionAttempt, attempt_id)
        ).state == DirectAcquisitionState.FAILED
        assert (await session.scalar(select(DownloadHistory))).state == DownloadState.FAILED
        assert (await session.get(Issue, issue_id)).status == IssueStatus.OWNED
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert source.is_file()


@pytest.fixture(autouse=True)
def paired_restore_enabled(monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

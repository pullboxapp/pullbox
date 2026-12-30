"""Import recovery must never adopt another registration by accident."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models import LibraryFile
from pullbox.models.import_job import (
    ImportedFile,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportSourceType,
)
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.import_completed_cleanup import (
    CompletedImportCleanupAction,
    apply_completed_import_cleanup,
    preview_completed_import_cleanup,
)
from pullbox.services.import_job_actions import rollback_action
from pullbox.ui.import_results_context import load_import_results_context
from tests.api.test_import_completed_cleanup_api import _csrf_header_for
from tests.integration.metadata_identity.test_import_archive_publication import owned
from tests.integration.metadata_identity.test_import_metadata_retry import fail_for_root
from tests.unit.test_import_deferred_recovery import add_file, seed

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


@pytest.mark.parametrize(
    "change", ["reused", "detached", "missing", "changed", "checksum", "mode", "baseline"]
)
async def test_registration_must_still_own_file(sec_db, tmp_path, change):
    async with owned(sec_db, tmp_path) as (path, _, plan, ids, _), sec_db.begin() as session:
        action = await session.get(ImportJobAction, ids[2])
        file = await session.get(ImportedFile, ids[1])
        library = await session.get(LibraryFile, plan.target.binding.library_file_id)
        original = path.read_bytes()
        current = path
        if change == "reused":
            current = path.rename(tmp_path / "unrelated.cbz")
            library.file_path = str(current)
            file.library_file_id = None
        elif change == "detached":
            file.library_file_id = None
        elif change == "missing":
            path.unlink()
        elif change == "mode":
            library.storage_mode = LibraryFileStorageMode.REFERENCED
        elif change == "baseline":
            library.file_hash = None
            library.source_signature = {**library.source_signature, "content_digest": "f" * 64}
        elif change == "checksum":
            library.file_hash = "a" * 64
        else:
            path.write_bytes(b"later edit")
        await session.flush()
        await rollback_action(
            session,
            action_id=action.id,
            action_type=action.action_type,
            payload=dict(action.payload),
            delete_series=AsyncMock(),
        )
        assert action.status == ImportJobActionStatus.ROLLBACK_FAILED
        assert await session.get(LibraryFile, library.id) is library
        if change != "missing":
            assert current.read_bytes() == (b"later edit" if change == "changed" else original)


async def test_preview_is_read_only_and_submit_rechecks_owner(
    authenticated_client, sec_db, tmp_path, monkeypatch
):
    calls = []
    monkeypatch.setattr("pullbox.api.v1.import_jobs.trigger_import_rollback", calls.append)
    async with owned(sec_db, tmp_path) as (path, _, _, ids, _):
        async with sec_db.begin() as session:
            job = await session.get(ImportJob, ids[0])
            job.import_started_at = datetime.now(UTC)
        url = f"/api/v1/import/{job.id}/rollback"
        before = path.read_bytes()
        response = await authenticated_client.get(url + "/preview")
        assert response.status_code == 200
        assert response.json()["managed"] == 1
        assert response.json()["can_rollback"]
        assert path.read_bytes() == before and not calls
        async with sec_db.begin() as session:
            file = await session.get(ImportedFile, ids[1])
            file.library_file_id = None
        result = await authenticated_client.post(
            url, headers=_csrf_header_for(authenticated_client)
        )
        assert result.status_code == 409
        assert not calls and path.read_bytes() == before
        preview = (await authenticated_client.get(url + "/preview")).json()
        assert preview["unverified"] == 1 and not preview["can_rollback"]


async def test_detached_metadata_does_not_offer_a_retry(authenticated_client, sec_db, tmp_path):
    async with owned(sec_db, tmp_path) as (_, _, plan, ids, _):
        await fail_for_root(sec_db, plan, ids)
        async with sec_db.begin() as session:
            file = await session.get(ImportedFile, ids[1])
            file.library_file_id = None
        page = await authenticated_client.get(f"/import/{ids[0]}/metadata-writes")
        assert "Retry metadata" not in page.text
        assert "no longer linked" in page.text
        assert "remains registered" not in page.text


async def test_unavailable_deferred_source_is_review_only(db_session, tmp_path):
    job, item, *_ = await seed(db_session, source_type=ImportSourceType.FILESYSTEM)
    job.source_path = str(tmp_path)
    path = tmp_path / "Tolkien.cbz"
    path.write_bytes(b"book")
    await add_file(
        db_session,
        job,
        item,
        file_path=str(path),
        file_name=path.name,
        source_signature=build_file_identity_signature(path),
    )
    action = CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
    preview = await preview_completed_import_cleanup(db_session, job.id, action, actor_id=42)
    path.unlink()
    ctx = await load_import_results_context(db_session, job)
    assert ctx["cleanup_safe_action_count"] == 0
    assert ctx["unavailable_sources"] == ("Tolkien.cbz",)
    assert ctx["follow_up_group_count"] > 0
    with pytest.raises(ValidationError):
        await apply_completed_import_cleanup(
            db_session,
            job.id,
            action,
            actor_id=42,
            preview_token=preview.preview_token,
        )


async def test_recheck_freezes_only_available_sources(db_session, tmp_path):
    from pullbox.models.import_job import ImportFileHandlingMode
    from pullbox.models.user import User
    from pullbox.services.import_deferred_recovery import load_deferred_rows

    job, item, *_ = await seed(db_session, source_type=ImportSourceType.FILESYSTEM)
    db_session.add(User(id=42, username="recovery-test", password_hash="unused"))
    job.source_path = str(tmp_path)
    job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
    job.move_to_library = False
    missing = tmp_path / "missing.cbz"
    available = tmp_path / "available.cbz"
    available.write_bytes(b"test")
    await add_file(db_session, job, item, file_path=str(missing), file_name=missing.name)
    included = await add_file(
        db_session, job, item, file_path=str(available), file_name=available.name
    )
    action = CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
    preview = await preview_completed_import_cleanup(db_session, job.id, action, actor_id=42)
    assert preview.examples == (available.name,)
    assert preview.affected_count == preview.affected_file_count == 1
    await apply_completed_import_cleanup(
        db_session, job.id, action, actor_id=42, preview_token=preview.preview_token
    )
    await db_session.commit()
    # A newly remounted path must not expand an already approved recheck.
    missing.write_bytes(b"returned")
    selected = await load_deferred_rows(db_session, job.id)
    assert [file.id for file, _ in selected] == [included.id]

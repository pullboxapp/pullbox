"""Deleting a series and deleting its file own different parts of the library."""

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile, LibraryFileVariant, Series
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.library import LibraryRoot, MatchConfidence
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.services.deletion_preview import DeleteScope
from pullbox.services.library_delete_service import _match_series_folder_record
from pullbox.services.series_service import SeriesService
from tests.integration.metadata_identity import test_archive_metadata_publication as publication
from tests.integration.metadata_identity import test_library_disposal as disposal

library = disposal.library


@pytest.mark.parametrize("rollback", [False, True])
async def test_keep_file_releases_only_match_scoped_data(library, rollback):
    factory, _, series, issue, file, path, trash = library
    original = {"ComicInfo.xml": "before", "MetronInfo.xml": "original"}
    async with factory.begin() as db:
        retained = await db.get(LibraryFile, file.id)
        retained.original_metadata = original
        retained.page_count = 28
        retained.naming_snapshot = {
            "source_path": "before.cbz",
            "metadata_sync_size": {"issue_id": issue.id},
            "direct_pack_output": {"proof": "old"},
            "download_registration": {"issue_id": issue.id},
        }
        decision = LibraryFileVariant(
            library_file_id=file.id, placement="saved", revision="1", evidence="old"
        )
        child = Series(title="Annual", sort_title="annual", parent_series_id=series.id)
        block = BlocklistEntry(
            series_id=series.id,
            issue_id=issue.id,
            release_title="Avoid me",
            release_title_normalized="avoid me",
            reason=BlocklistReason.MANUAL,
        )
        db.add_all([child, decision, block])
    async with factory() as db:
        await SeriesService.delete(db, series.id)
        if rollback:
            await db.rollback()
        else:
            await db.commit()
    async with factory() as db:
        kept = await db.get(LibraryFile, file.id)
        assert kept.issue_id == (issue.id if rollback else None)
        assert kept.match_confidence == (
            file.match_confidence if rollback else MatchConfidence.UNMATCHED
        )
        assert kept.file_hash == file.file_hash and kept.page_count == 28
        assert (
            await db.scalar(select(LibraryFile.original_metadata).where(LibraryFile.id == file.id))
            == original
        )
        assert kept.naming_snapshot["source_path"] == "before.cbz"
        assert ("metadata_sync_size" in kept.naming_snapshot) == rollback
        assert ("direct_pack_output" in kept.naming_snapshot) == rollback
        assert ("download_registration" in kept.naming_snapshot) == rollback
        assert bool(await db.get(LibraryFileVariant, decision.id)) == rollback
        saved = await db.get(BlocklistEntry, block.id)
        assert saved is not None and saved.release_title == "Avoid me"
        assert saved.series_id == (series.id if rollback else None)
        assert saved.issue_id == (issue.id if rollback else None)
        assert (await db.get(Series, child.id)).parent_series_id == (
            series.id if rollback else None
        )
    assert path.read_bytes() == b"saved" and not trash.exists()


@pytest.mark.parametrize("via", ["issue", "browser"])
async def test_file_removal_resets_only_file_integrity(library, via):
    factory, _, series, issue, _, _, _ = library
    async with factory.begin() as db:
        row = await db.get(Issue, issue.id)
        row.integrity_status = "corrupt"
        row.integrity_checked_at = "yesterday"
        row.integrity_details = '{"error": "bad archive"}'
        row.page_count = 32
        row.title = "Issue title"
    async with factory.begin() as db:
        await disposal._delete(db, library, via)
    async with factory() as db:
        row = await db.get(Issue, issue.id)
        assert row.series_id == series.id and row.title == "Issue title" and row.page_count == 32
        assert (row.integrity_status, row.integrity_checked_at, row.integrity_details) == (
            "unchecked",
            None,
            "{}",
        )


def _link(sid, namespace, external_id="512"):
    return SeriesExternalIdentity(
        series_id=sid,
        identity_namespace=IdentityNamespace(namespace),
        external_id=external_id,
        verification_state=IdentityVerificationState.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )


@pytest.mark.parametrize(
    ("ns", "prefix"),
    [
        ("metron", "met"),
        ("metron", "metron"),
        ("gcd", "gcd"),
        ("comicvine", "cv"),
        ("locg", "locg"),
    ],
)
async def test_verified_provider_folder_is_shared_by_browser_and_series(library, ns, prefix):
    factory, _, series, _, file, path, _ = library
    target = path.parent.with_name(f"Comics [{prefix}-512]")
    path.parent.rename(target)
    async with factory.begin() as db:
        db.add(_link(series.id, ns))
        (await db.get(LibraryFile, file.id)).file_path = str(target / path.name)
    async with factory() as db:
        assert await _match_series_folder_record(db, target) == (series.id, series.title)
        assert (await DeleteScope.series([series.id]).preview(db, 7)).folders == [str(target)]


async def test_duplicate_and_conflicting_provider_folders_stay_protected(library):
    factory, _, series, _, _, path, _ = library
    async with factory.begin() as db:
        db.add_all([_link(series.id, "metron"), _link(series.id, "gcd", "213")])
    unrelated = path.parent.with_name("Other [met-512]")
    unrelated.mkdir()
    conflict = path.parent.with_name("Comics [met-512] [gcd-214]")
    conflict.mkdir()
    async with factory() as db:
        assert await _match_series_folder_record(db, unrelated) is None
        assert await _match_series_folder_record(db, conflict) is None
        assert (await DeleteScope.series([series.id]).preview(db, 7)).folders == [str(path.parent)]


async def test_staging_remnants_and_unregistered_books_are_distinguished(library):
    factory, _, series, _, _, path, _ = library
    stage = path.parent / ".pullbox-metadata-stage-12345678"
    stage.mkdir()
    scratch = stage / "metadata.cbz"
    scratch.write_bytes(path.read_bytes())
    unknown = path.with_name("metadata.cbz")
    unknown.write_bytes(b"mine")
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, 7)
        assert preview.staging_files == [str(scratch)]
        assert preview.unregistered_files == [str(unknown)]
        assert preview.protected_folders == [str(path.parent)]
    async with factory.begin() as db:
        await disposal._delete(db, library, "detail", folder=True)
    assert scratch.read_bytes() == b"saved" and unknown.read_bytes() == b"mine"


async def test_late_file_in_protected_folder_requires_new_review(library):
    factory, _, series, _, _, path, trash = library
    unknown = path.with_name("comic.cbr")
    unknown.write_bytes(b"mine")
    scope = DeleteScope.series([series.id])
    async with factory() as db:
        preview = await scope.preview(db, 7)
    unknown.rename(path.with_name("new.cbr"))
    async with factory() as db:
        with pytest.raises(ValidationError, match="selection changed"):
            await scope.confirm(db, 7, preview.tokens["folder"], delete_folder=True)
    assert path.exists() and not trash.exists()


async def test_pending_metadata_work_preserves_match_and_distinguishes_live_stage(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    path, fid = await publication.seed_archive(factory, tmp_path.resolve())
    async with factory.begin() as db:
        series = await db.scalar(select(Series))
        series.path = str(path.parent)
        file = await db.get(LibraryFile, fid)
        (await db.get(LibraryRoot, file.library_root_id)).path = str(path.parent.parent)
    async with publication.prepare_registered(factory, path, fid) as (_, staged, plan):
        await publication.record(factory, plan)
        async with factory() as db:
            preview = await DeleteScope.series([series.id]).preview(db, 7)
            assert preview.reserved_staging_files == [str(staged.path)]
            assert not preview.staging_files
            with pytest.raises(ValidationError, match="pending"):
                await SeriesService.delete(db, series.id)
        assert staged.path.exists() and path.exists()
        async with factory() as db:
            assert (await db.get(LibraryFile, file.id)).issue_id == file.issue_id


async def test_adjacent_wrong_series_with_same_cv_id_not_inferred(library):
    factory, _, series, _, _, path, _ = library
    missing = path.parent.with_name("Comics [cv-512]")
    path.parent.rename(missing)
    unrelated = path.parent.with_name("Other [cv-512]")
    unrelated.mkdir()
    async with factory.begin() as db:
        (await db.get(Series, series.id)).comicvine_id = 512
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, 7)
        assert str(unrelated) not in preview.folders
        assert str(missing) not in preview.folders


async def test_matching_stale_locg_parent_without_file_cannot_select_edition(library):
    factory, _, series, _, _, path, _ = library
    target = path.parent.with_name("Comics [locg-512]")
    path.parent.rename(target)
    async with factory.begin() as db:
        db.add(_link(series.id, "locg"))
    async with factory() as db:
        assert await _match_series_folder_record(db, target) is None
        assert not (await DeleteScope.series([series.id]).preview(db, 7)).folders


async def test_conflicting_registered_folder_never_selects_other_series_in_browser(library):
    factory, _, series, _, file, path, _ = library
    target = path.parent.with_name("Comics [met-513]")
    path.parent.rename(target)
    async with factory.begin() as db:
        db.add(_link(series.id, "metron"))
        (await db.get(Series, series.id)).path = str(target)
        (await db.get(LibraryFile, file.id)).file_path = str(target / path.name)
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, 7)
        assert not preview.folders and preview.protected_folders == [str(target)]
        with pytest.raises(ValidationError, match="Series Details"):
            await _match_series_folder_record(db, target)

"""Database Check must not silently inherit new ownership or claim another file's history."""

from uuid import uuid4

import pytest
from sqlalchemy import select, update

from pullbox.models import Issue, LibraryFile, LibraryRoot
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.issue import IssueStatus
from pullbox.models.issue_variant import IssueCoverRecovery, IssueVariant, LibraryFileVariant
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.services import series_rescan_registration
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_database_check import _preview
from tests.integration.metadata_identity.test_database_check_recovery import _job, _seed


async def _edit(factory, field, file_id, issue_id):
    async with factory.begin() as db:
        if field == "issue":
            (await db.scalar(select(IssueExternalIdentity))).external_id = "303"
        if field == "series":
            (await db.scalar(select(SeriesExternalIdentity))).revision += 1
        if field == "chapter":
            db.add(
                IssueStoryArc(
                    story_arc=StoryArc(name="New arc", source_kind="pullbox"),
                    source_kind="pullbox",
                    resolution_state="resolved",
                    issue_id=issue_id,
                    source_ordinal=1,
                    sequence_number=1,
                )
            )
        if field == "metadata":
            (await db.get(LibraryFile, file_id)).original_metadata = {"ComicInfo.xml": "Yg=="}


@pytest.mark.parametrize(
    "operation,change",
    [
        ("reindex", "issue"),
        ("move", "series"),
        ("remove", "chapter"),
        ("remove", "metadata"),
    ],
)
@pytest.mark.parametrize("stage", ["preview", "undo"])
async def test_owner_or_record_changes_stop_repair(
    identity_probe_db, tmp_path, operation, change, stage
):
    _, factory, _ = identity_probe_db
    root, _, issue, file, path = await _seed(factory, tmp_path)
    data = path.read_bytes()
    moved = path
    if operation == "move":
        moved = path.rename(path.with_name("New name.cbz"))
    if operation == "remove":
        path.unlink()
    config = await _preview(factory, root, "reindex" if operation == "reindex" else "orphans stale")
    if operation == "remove":
        config["actions"][0]["operation"] = "remove"
    if stage == "preview":
        await _edit(factory, change, file.id, issue.id)
        assert (await _job(factory, config)).warning_count == 1
    else:
        job = await _job(factory, config)
        assert not job.warning_count
        if operation == "remove":
            path.write_bytes(data)
        elif operation == "move":
            moved.rename(path)
        if operation == "remove" and change == "metadata":
            change = "series"
        await _edit(factory, change, file.id, issue.id)
        await _job(factory, undo=job.id, failed=True)
    async with factory() as db:
        row = await db.get(LibraryFile, file.id)
        if stage == "undo" and operation == "remove":
            assert row is None
        else:
            assert row.file_path == str(moved if stage == "undo" else path)
            assert row.page_count == (2 if stage == "undo" and operation == "reindex" else 71)


@pytest.mark.parametrize("change", ["none", "edited", "missing", "reassigned"])
async def test_recover_only_the_same_detached_history(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    root, _, issue, file, path = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        sync = ArchiveMetadataPublication(
            library_file_id=file.id,
            operation_id=str(uuid4()),
            state=PublicationState.FINALIZED,
            plan_json='{"previous":1}',
        )
        conversion = LibraryConversion(
            library_file_id=file.id,
            operation_id=str(uuid4()),
            active=False,
            state="complete",
            plan_json='{"previous":2}',
        )
        db.add_all([sync, conversion])
    data = path.read_bytes()
    path.unlink()
    config = await _preview(factory, root, "orphans")
    config["actions"][0]["operation"] = "remove"
    job = await _job(factory, config)
    assert not job.warning_count
    path.write_bytes(data)
    async with factory.begin() as db:
        assert (await db.get(ArchiveMetadataPublication, sync.id)).library_file_id is None
        row = await db.get(LibraryConversion, conversion.id)
        assert row.library_file_id is None
        if change == "edited":
            row.plan_json = '{"previous":3}'
        elif change == "missing":
            await db.delete(row)
        elif change == "reassigned":
            db.add(
                LibraryFile(
                    id=file.id + 100,
                    library_root_id=root.id,
                    file_path=str(path.with_name("other.cbz")),
                    file_name="other.cbz",
                    file_size=file.file_size,
                    file_format=file.file_format,
                    file_modified_at=file.file_modified_at,
                )
            )
            await db.flush()
            row.library_file_id = file.id + 100
    changed = change != "none"
    await _job(factory, undo=job.id, failed=changed)
    async with factory() as db:
        expected = None if changed else file.id
        publication = await db.get(ArchiveMetadataPublication, sync.id)
        assert publication.library_file_id == expected
        assert publication.plan_json == sync.plan_json
        record = await db.get(LibraryConversion, conversion.id)
        if change == "missing":
            assert record is None
        else:
            assert record.library_file_id == (file.id + 100 if change == "reassigned" else expected)
        assert ((await db.get(LibraryFile, file.id)) is None) == changed
        assert (await db.get(Issue, issue.id)).status.value == ("wanted" if changed else "owned")
    assert path.read_bytes() == data


@pytest.mark.parametrize("change", ["none", "replaced", "no_baseline", "wrong_owner"])
async def test_file_root_correction_only_updates_the_verified_root(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    root, _, issue, file, path = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        wrong = LibraryRoot(name="Other", path=str(tmp_path / "other"), enabled=True)
        db.add(wrong)
        await db.flush()
        row = await db.get(LibraryFile, file.id)
        row.library_root_id = wrong.id
        if change == "no_baseline":
            row.file_hash = None
            row.source_signature = {}
    config = await _preview(factory, root, "referential")
    (action,) = config["actions"]
    if change == "no_baseline":
        assert action["operation"] == "skip"
        return
    assert action["operation"] == "repair"
    if change == "replaced":
        path.write_bytes(b"different comic")
    if change == "wrong_owner":
        await _edit(factory, "issue", file.id, issue.id)
    job = await _job(factory, config)
    assert job.warning_count == int(change != "none")
    async with factory() as db:
        row = await db.get(LibraryFile, file.id)
        assert row.library_root_id == (root.id if change == "none" else wrong.id)
        assert row.file_modified_at == file.file_modified_at
        assert row.file_hash == file.file_hash and row.source_signature == file.source_signature


@pytest.mark.parametrize("change", ["history", "metadata", "issue"])
async def test_later_changes_protect_a_new_registration(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    root, _, issue, file, path = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        await db.delete(await db.get(LibraryFile, file.id))
        (await db.get(Issue, issue.id)).status = IssueStatus.WANTED
    config = await _preview(factory, root, "stale")
    job = await _job(factory, config)
    assert not job.warning_count
    async with factory.begin() as db:
        fid = (await db.scalar(select(LibraryFile))).id
        if change == "history":
            db.add(
                LibraryConversion(
                    library_file_id=fid,
                    operation_id=str(uuid4()),
                    active=False,
                    state="complete",
                    plan_json="{}",
                )
            )
    if change != "history":
        await _edit(factory, change, fid, issue.id)
    await _job(factory, undo=job.id, failed=True)
    async with factory() as db:
        assert (await db.get(LibraryFile, fid)).file_path == str(path)
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED


@pytest.mark.parametrize("stage", ["repair", "rollback"])
async def test_missing_record_never_discards_an_unrecoverable_cover(
    identity_probe_db, tmp_path, stage
):
    _, factory, _ = identity_probe_db
    root, _, _, file, path = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, file.id))
        if stage == "repair":
            (await db.get(IssueVariant, chosen)).variant_key = "changed"
    data = path.read_bytes()
    path.unlink()
    config = await _preview(factory, root, "orphans")
    config["actions"][0]["operation"] = "remove"
    job = await _job(factory, config)
    if stage == "repair":
        assert job.warning_count == 1
        async with factory() as db:
            assert await db.scalar(select(LibraryFileVariant.variant_id)) == chosen
            assert await db.get(LibraryFile, file.id)
        return
    assert not job.warning_count
    path.write_bytes(data)
    async with factory.begin() as db:
        (await db.get(IssueVariant, chosen)).variant_key = "changed"
    await _job(factory, undo=job.id, failed=True)
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) is None
        assert await db.scalar(select(IssueCoverRecovery.variant_id)) == chosen


async def test_registration_rechecks_membership_after_inspection(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    root, _, issue, file, _ = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        await db.delete(await db.get(LibraryFile, file.id))
        (await db.get(Issue, issue.id)).status = IssueStatus.WANTED
    config = await _preview(factory, root, "stale")
    acquire = series_rescan_registration.lock_file_mutation_admission

    async def changed(db):
        await acquire(db)
        await db.execute(
            update(SeriesExternalIdentity).values(revision=SeriesExternalIdentity.revision + 1)
        )

    monkeypatch.setattr(series_rescan_registration, "lock_file_mutation_admission", changed)
    assert (await _job(factory, config)).warning_count == 1
    async with factory() as db:
        assert await db.scalar(select(LibraryFile.id)) is None

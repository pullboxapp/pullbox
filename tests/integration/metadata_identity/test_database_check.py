"""Database Check must preserve ownership, even when a preview goes stale."""

import os
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, LibraryRoot, Series, SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services import file_variants
from pullbox.utilities.executors.db_check_cleanup import DBCheckCleanupExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, UtilityJob
from pullbox.utilities.router import db_check_preview
from pullbox.utilities.schemas import DBCheckPreviewRequest
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_rescan_ownership import ID, _folder


async def _preview(factory, root, checks="orphans stale referential"):
    async with factory() as db:
        result = await db_check_preview(
            DBCheckPreviewRequest(checks=checks.split(), library_root=root.path), None, db
        )
    return dict(
        mode="execute",
        library_root=root.path,
        checks=checks.split(),
        actions=[
            dict(
                operation=f.suggested_action,
                record_id=f.record_id,
                record_type=f.record_type,
                file_path=f.file_path,
                description=f.description,
                context=f.context,
            )
            for f in result.findings
        ],
    )


async def _apply(factory, config):
    manager = JobQueueManager(factory)
    manager.register_executor("db_check_cleanup", DBCheckCleanupExecutor)
    async with factory.begin() as db:
        job = await manager.create_job(db, "db_check_cleanup", "Database Check", config)
    await manager.dispatch_next()
    async with factory() as db:
        done = await db.get(UtilityJob, job.id)
        assert done.state == JobState.COMPLETED, done.error_message
        return done.warning_count


def _change(path: Path) -> None:
    stat = path.stat()
    path.write_bytes(path.read_bytes().replace(b"cover", b"other"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


async def test_arc_sharing_parent_root_does_not_hide_nested_library(identity_probe_db, tmp_path):
    from pullbox.models.story_arc import StoryArc, StoryArcSourceKind

    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, _, folder = await _folder(db, tmp_path)
        db.add(LibraryRoot(name="parent", path=str(tmp_path), enabled=True))
        db.add(
            StoryArc(
                name="Arc",
                source_kind=StoryArcSourceKind.PULLBOX,
                policy_snapshot={"mode": "copy", "destination_root": str(tmp_path)},
            )
        )
        _comic(folder, "scan.cbz", mi=ID)
        await db.commit()
    result = await _preview(factory, root, "stale")
    assert [a["operation"] for a in result["actions"]] == ["add"]


@pytest.mark.parametrize("case", ["both", "partial", "busy", "linked"])
async def test_series_repair_requires_the_whole_folder(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, series, issue, folder = await _folder(db, tmp_path)
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        db.add(other)
        await db.flush()
        one = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        two = _comic(folder, "Harbor Lights 004.cbz", ci="<Number>4</Number>")
        db.add_all([_owned(root, issue, one), _owned(root, other, two)])
        await db.commit()
    dest = folder.rename(folder.with_name("New folder"))
    if case == "partial":
        (dest / two.name).unlink()
    if case == "linked":
        (tmp_path / "hardlink.cbz").hardlink_to(dest / one.name)
    config = await _preview(factory, root)
    if case in {"partial", "linked"}:
        assert config["actions"] and all(a["operation"] == "skip" for a in config["actions"])
        return
    assert [a["operation"] for a in config["actions"]] == ["repair"]
    if case == "busy":
        _change(dest / two.name)
    assert await _apply(factory, config) == int(case == "busy")
    expected = dest if case == "both" else folder
    async with factory() as db:
        assert (await db.get(Series, series.id)).path == str(expected)
        assert {Path(p) for p in await db.scalars(select(LibraryFile.file_path))} == {
            expected / one.name,
            expected / two.name,
        }


async def test_only_selected_library_content_is_scanned(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, issue, folder = await _folder(db, tmp_path)
        for name in [
            ".pullbox-metadata-stage-foo",
            ".pullbox-conversion-test",
            ".trash",
            "Custom trash",
            "Other root",
        ]:
            part = folder / name
            part.mkdir()
            _comic(part, "hidden.cbz")
        db.add(SystemConfig(key="utility_trash_folder", value=str(folder / "Custom trash")))
        db.add(LibraryRoot(path=str(folder / "Other root"), name="nested", enabled=False))
        missing = tmp_path / "offline"
        other = LibraryRoot(path=str(missing), name="offline", enabled=True)
        db.add(other)
        await db.flush()
        file = _owned(other, issue, _comic(folder, "vanished.cbz"))
        file.file_path = str(missing / file.file_name)
        db.add(file)
        (folder / file.file_name).unlink()
        (folder / "link.cbz").symlink_to(folder / "Custom trash" / "hidden.cbz")
        await db.commit()
    assert not (await _preview(factory, root, "orphans stale"))["actions"]


@pytest.mark.parametrize(
    "case", ["file", "folder", "changed", "returned", "duplicate", "disabled", "arc_failure"]
)
async def test_move_is_one_revalidated_repair(identity_probe_db, tmp_path, case, monkeypatch):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, series, issue, folder = await _folder(db, tmp_path)
        old = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        file = _owned(root, issue, old)
        db.add(file)
        await db.flush()
        chosen = await _choose_cover(db, file)
        await db.commit()
    if case in {"folder", "arc_failure"}:
        target = folder.rename(folder.with_name("Moved Harbor")) / old.name
    else:
        target = old.rename(folder / "renamed.cbz")
    if case == "duplicate":
        (folder / "second.cbz").write_bytes(target.read_bytes())
    config = await _preview(factory, root)
    actions = config["actions"]
    if case == "duplicate":
        assert actions and all(a["operation"] == "skip" for a in actions)
        return
    assert [a["operation"] for a in actions] == ["repair"], actions
    if case == "changed":
        _change(target)
    if case == "returned":
        old.write_bytes(target.read_bytes())
    if case == "disabled":
        async with factory.begin() as db:
            (await db.get(LibraryRoot, root.id)).enabled = False
    if case == "arc_failure":

        async def fail_arc_update(*args):
            raise ValidationError("Arc placement unavailable")

        monkeypatch.setattr(
            "pullbox.services.db_check_files.register_arc_file_changes", fail_arc_update
        )
    moved = case in {"file", "folder"}
    assert await _apply(factory, config) == int(not moved)
    async with factory() as db:
        row = (await db.scalars(select(LibraryFile))).one()
        assert row.id == file.id and row.file_hash == file.file_hash
        assert row.storage_mode == LibraryFileStorageMode.MANAGED
        assert row.file_path == str(target if moved else old)
        if moved:
            assert row.source_signature["resolved_path"] == str(target)
        assert (await db.get(Series, series.id)).path == str(target.parent if moved else folder)
        assert (await file_variants.review(db, issue.id, row.id)).variant_id == chosen


@pytest.mark.parametrize(
    "case", ["verified", "bad_id", "filename", "shared", "damaged", "changed", "duplicate"]
)
async def test_only_verified_unique_files_can_be_added(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, series, issue, folder = await _folder(db, tmp_path)
        if case == "shared":
            db.add(
                Series(
                    title="Second", sort_title="second", library_root_id=root.id, path=series.path
                )
            )
        path = _comic(
            folder,
            "Harbor Lights 003.cbz",
            mi="" if case == "filename" else ID.replace("101", "999") if case == "bad_id" else ID,
        )
        if case == "damaged":
            path.write_bytes(b"broken")
        if case == "duplicate":
            _comic(folder, "other.cbz", mi=ID)
        await db.commit()
    config = await _preview(factory, root)
    actions = config["actions"]
    if case not in {"verified", "changed"}:
        assert actions and all(
            a["operation"] == "skip" and a["context"]["import_review"] for a in actions
        )
        return
    assert [a["operation"] for a in actions] == ["add"], actions
    if case == "changed":
        _change(path)
    assert await _apply(factory, config) == int(case == "changed")
    async with factory() as db:
        row = await db.scalar(select(LibraryFile))
        if case == "changed":
            assert row is None
        else:
            assert row.issue_id == issue.id and row.page_count == 2
            assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED


@pytest.mark.parametrize("mode", ["missing", "reindex", "replaced"])
async def test_no_cleanup_or_reindex_of_unverified_bytes(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, issue, folder = await _folder(db, tmp_path)
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        file = _owned(root, issue, path)
        file.page_count = 101
        db.add(file)
        await db.commit()
    if mode == "missing":
        path.unlink()
        config = await _preview(factory, root)
        (action,) = config["actions"]
        assert action["operation"] == "skip"
        action["operation"] = "delete"
        path.write_bytes(b"returned")
        assert await _apply(factory, config)
    else:
        config = await _preview(factory, root, "reindex")
        if mode == "replaced":
            _change(path)
        assert await _apply(factory, config) == int(mode == "replaced")
    async with factory() as db:
        assert (await db.get(LibraryFile, file.id)).page_count == (2 if mode == "reindex" else 101)


@pytest.mark.parametrize("stage", ["preview", "apply"])
async def test_checksum_move_never_overrules_a_provider_tag(identity_probe_db, tmp_path, stage):
    from pullbox.models.metadata_identity import IssueExternalIdentity

    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, issue, folder = await _folder(db, tmp_path)
        old = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        db.add(_owned(root, issue, old))
        await db.commit()
    new_id = 101 if stage == "apply" else 999
    target = old.rename(folder / f"Harbor Lights 003 [met-{new_id}].cbz")
    config = await _preview(factory, root)
    if stage == "apply":
        assert [a["operation"] for a in config["actions"]] == ["repair"]
        async with factory.begin() as db:
            link = (await db.scalars(select(IssueExternalIdentity))).one()
            link.external_id = "888"
        assert await _apply(factory, config) == 1
    else:
        assert config["actions"] and all(a["operation"] == "skip" for a in config["actions"])
    async with factory() as db:
        assert (await db.scalars(select(LibraryFile))).one().file_path == str(old)
    assert target.is_file()

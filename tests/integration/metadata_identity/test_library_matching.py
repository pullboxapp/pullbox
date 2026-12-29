"""Library matching must not split ownership from the verified file assignment."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.events import EventBus, FileMatched
from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, MatchConfidence
from pullbox.services.library_service import LibraryService
from pullbox.services.matching_service import MatchingService
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned


async def _unlinked(session, root, issue, path):
    file = _owned(root, issue, path)
    file.issue_id = None
    file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    file.match_confidence = MatchConfidence.UNMATCHED
    issue.status = IssueStatus.WANTED
    session.add(file)
    await session.flush()
    return file


async def test_queue_tracks_assignments_not_confidence(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path)
        loose = await _unlinked(session, root, issue, _comic(folder, "missing.cbz"))
        loose.match_confidence = MatchConfidence.HIGH
        primary = _owned(root, issue, _comic(folder, "primary.cbz"))
        primary.match_confidence = MatchConfidence.UNMATCHED
        copy = _owned(root, issue, _comic(folder, "copy.cbz"))
        copy.issue_id, copy.copy_issue_id = None, issue.id
        copy.storage_mode = LibraryFileStorageMode.REFERENCED
        copy.match_confidence = MatchConfidence.UNMATCHED
        session.add_all([primary, copy])
        await session.flush()
        assert await LibraryService.get_unmatched(session) == [loose]
        stats = await LibraryService.get_stats(session)
        assert stats["matched"] == 2 and stats["unmatched"] == 1


@pytest.mark.parametrize("namespace", list(IdentityNamespace))
async def test_verified_issue_from_either_document(identity_probe_db, tmp_path, namespace):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path, namespace)
        path = _comic(
            folder, "unknown.cbz", mi=f'<IDS><ID source="{namespace.value}">101</ID></IDS>'
        )
        file = await _unlinked(session, root, issue, path)
        result = await MatchingService(EventBus()).match_file(session, file)
        assert result == MatchConfidence.HIGH
        assert file.issue_id == issue.id and issue.status == IssueStatus.OWNED


@pytest.mark.parametrize(
    "ci,mi,kind",
    [
        ("<Number>4</Number>", "", IssueType.ISSUE),
        ("<Format>Trade Paperback</Format>", "", IssueType.HC),
        ("", '<IDS><ID source="Metron">102</ID></IDS>', IssueType.ISSUE),
        ("", "<Number>4</Number>", IssueType.ISSUE),
        ("<Format>Annual</Format>", "", IssueType.ISSUE),
        ("<Series>Another Series</Series>", "", IssueType.ISSUE),
    ],
)
async def test_contradictions_override_exact_cv_and_filename(
    identity_probe_db, tmp_path, ci, mi, kind
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path)
        issue.comicvine_id = 99
        issue.issue_type = kind
        path = _comic(
            folder,
            "Harbor Lights 003.cbz",
            ci=ci + "<Web>https://comicvine.gamespot.com/book/4000-99/</Web>",
            mi=mi,
        )
        file = await _unlinked(session, root, issue, path)
        service = MatchingService(EventBus())
        assert await service.match_file(session, file) == MatchConfidence.UNMATCHED
        with pytest.raises(ValidationError):
            await service.manual_match(session, file.id, issue.id)
        assert file.issue_id is None and issue.status == IssueStatus.WANTED
        assert await LibraryService.get_unmatched(session) == [file]


async def test_series_alone_stays_in_queue(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path)
        path = _comic(folder, "loose.cbz", ci="<Series>Harbor Lights</Series>")
        file = await _unlinked(session, root, issue, path)
        await MatchingService(EventBus()).match_file(session, file)
        assert await LibraryService.get_unmatched(session) == [file]
        assert file.issue_id is None and file.parsed_series == "Harbor Lights"


@pytest.mark.parametrize(
    "condition", ["verified", "changed-name", "no-baseline", "wrong-id", "different-xml"]
)
async def test_generated_name_is_not_an_independent_claim(identity_probe_db, tmp_path, condition):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path, IdentityNamespace.COMICVINE)
        issue.comicvine_id = 101
        issue.issue_type = IssueType.ANNUAL
        series.title = "Harbor Lights 2024 Annual"
        path = _comic(
            folder,
            "Harbor Lights 2024 Annual (2024) Annual #003.cbz",
            ci="<Number>4</Number>" if condition == "different-xml" else "<Number>3</Number>",
            mi='<IDS><ID source="comicvine">101</ID></IDS>',
        )
        file = await _unlinked(session, root, issue, path)
        file.naming_snapshot = {
            "rename_enabled": True,
            "target_file_name": "former.cbz" if condition == "changed-name" else path.name,
            "series": {"id": series.id},
            "issue": {
                "id": issue.id,
                "comicvine_id": 102 if condition == "wrong-id" else 101,
                "issue_number_text": "3",
            },
        }
        if condition == "no-baseline":
            file.file_hash = None
            file.source_signature = {}
        await session.flush()
        await MatchingService(EventBus()).match_file(session, file)
        assert file.issue_id == (issue.id if condition == "verified" else None)


async def test_manual_ownership_and_rollback(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        series.monitored = True
        path = _comic(folder, "unknown.cbz")
        file = await _unlinked(session, root, issue, path)
        file.file_hash = None
        file.source_signature = {}
        await session.commit()
        fid, iid = file.id, issue.id
        original = path.read_bytes()
        service = MatchingService(EventBus())
        await service.manual_match(session, fid, iid)
        assert file.file_hash and issue.status == IssueStatus.OWNED
        assert file.issue_id == iid and file.match_confidence == MatchConfidence.MANUAL
        await service.unmatch_file(session, fid)
        assert file.issue_id is None and issue.status == IssueStatus.WANTED
        await service.manual_match(session, fid, iid)
        await session.rollback()
    async with factory() as session:
        file = await session.get(LibraryFile, fid)
        assert file.issue_id is None and file.file_hash is None
        assert (await session.get(Issue, iid)).status == IssueStatus.WANTED
        assert path.read_bytes() == original


async def test_replaced_registration_since_queue_render(identity_probe_db, tmp_path):
    from pullbox.services.library_match_ownership import match_revision

    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path)
        path = _comic(folder, "unknown.cbz")
        file = await _unlinked(session, root, issue, path)
        revision = match_revision(file)
        file.file_name = "renamed.cbz"
        file.file_path = str(path.rename(folder / file.file_name))
        await session.commit()
        await session.refresh(file)
        with pytest.raises(ValidationError, match="changed"):
            await MatchingService(EventBus()).manual_match(
                session, file.id, issue.id, revision=revision
            )
        assert file.issue_id is None and issue.status == IssueStatus.WANTED


async def test_undated_identical_runs_do_not_match_first_result(identity_probe_db, tmp_path):
    from pullbox.models.series import Series

    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        another = Series(title=series.title, sort_title=series.sort_title, year_start=2012)
        session.add(another)
        await session.flush()
        session.add(Issue(series_id=another.id, issue_number=3))
        file = await _unlinked(session, root, issue, _comic(folder, "Harbor Lights 003.cbz"))
        assert (
            await MatchingService(EventBus()).match_file(session, file) == MatchConfidence.UNMATCHED
        )
        assert file.issue_id is None


@pytest.mark.parametrize(
    "failure", ["missing", "replaced", "symlink", "root", "owned", "busy", "stale", "other"]
)
async def test_refuse_unsafe_or_stale_selection(identity_probe_db, tmp_path, failure):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        path = _comic(folder, "loose.cbz")
        file = await _unlinked(session, root, issue, path)
        if failure == "missing":
            path.unlink()
        elif failure == "replaced":
            path.write_bytes(path.read_bytes().replace(b"cover", b"other"))
        elif failure == "symlink":
            path.symlink_to(path.rename(tmp_path / "outside.cbz"))
        elif failure == "root":
            root.enabled = False
        elif failure == "owned":
            issue.status = IssueStatus.OWNED
        elif failure == "busy":
            issue.status = IssueStatus.DOWNLOADING
        elif failure == "stale":
            other = Issue(series_id=series.id, issue_number=4, status=IssueStatus.OWNED)
            session.add(other)
            await session.flush()
            file.issue_id = other.id
            file.match_confidence = MatchConfidence.MANUAL
        elif failure == "other":
            session.add(_owned(root, issue, _comic(folder, "other.cbz")))
            issue.status = IssueStatus.WANTED
        await session.commit()
        before = file.issue_id, file.match_confidence, issue.status
        bus = EventBus()
        emitted = []
        bus.subscribe(FileMatched, emitted.append)
        with pytest.raises(ValidationError):
            await MatchingService(bus).manual_match(session, file.id, issue.id)
        assert before == (file.issue_id, file.match_confidence, issue.status)
        assert not emitted


async def test_competing_primary_matches(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, _, issue, folder = await _catalog(session, tmp_path)
        first = await _unlinked(session, root, issue, _comic(folder, "a.cbz"))
        second = await _unlinked(session, root, issue, _comic(folder, "b.cbz"))
        await session.commit()

    async def claim(fid):
        try:
            async with factory.begin() as session:
                await MatchingService(EventBus()).manual_match(session, fid, issue.id)
        except ValidationError:
            return False
        return True

    assert sum(await asyncio.gather(claim(first.id), claim(second.id))) == 1
    async with factory() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(LibraryFile).where(LibraryFile.issue_id == issue.id)
                    )
                )
            )
            == 1
        )
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED

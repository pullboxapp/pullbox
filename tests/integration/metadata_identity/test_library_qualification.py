"""Offline qualification for the path from a queue preview to durable ownership."""

import asyncio
import hashlib

import pytest
from sqlalchemy import event, select

from pullbox.api.v1.search import search_library
from pullbox.core.archive_metadata import original_documents
from pullbox.core.events import EventBus, FileMatched
from pullbox.core.exceptions import ValidationError
from pullbox.models.download import DownloadState
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.issue_variant import IssueVariant, LibraryFileVariant
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, MatchConfidence
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.file_variants import placement
from pullbox.services.library_match_ownership import match_revision
from pullbox.services.library_service import LibraryService
from pullbox.services.matching_service import MatchingService
from pullbox.services.pull_list import issue_flags
from pullbox.services.reader_eligibility import readable_issue
from pullbox.ui.library_routes import load_library_file_summary
from pullbox.ui.matching_review import issue_details, review_file
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_library_matching import _unlinked
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned


async def test_library_size_is_an_exact_integer(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        root, _, issue, folder = await _catalog(s, tmp_path)
        assert (await LibraryService.get_stats(s))["total_size_bytes"] == 0
        row = await _unlinked(s, root, issue, _comic(folder, "loose.cbz"))
        row.file_size = 2**53 + 1
        await s.flush()
        total = (await LibraryService.get_stats(s))["total_size_bytes"]
        assert type(total) is int
        assert total == row.file_size


async def _assert_views(session, fid, iid, *, matched):
    library = await load_library_file_summary(session)
    stats = await LibraryService.get_stats(session)
    queue = await LibraryService.get_unmatched(session)
    debt = await DashboardIntelligenceService(session)._load_review_debt(None)
    search = await search_library(object(), session, q="loose", limit=10)
    assert library[:2] == (1, int(matched))
    assert stats["matched"] == int(matched)
    assert stats["unmatched"] == debt.unmatched_backlog == int(not matched)
    assert [f.id for f in queue] == ([] if matched else [fid])
    assert [(r.file_id, r.matched) for r in search] == [(fid, matched)]
    flags = issue_flags()
    assert bool(await session.scalar(select(flags.c.owned).where(flags.c.id == iid))) == matched
    assert await session.scalar(select(readable_issue()).where(Issue.id == iid)) == matched


@pytest.mark.parametrize("storage", list(LibraryFileStorageMode))
async def test_preview_rollback_and_confirmation_across_reconnect(
    identity_probe_db, tmp_path, storage
):
    engine, factory, _ = identity_probe_db
    async with factory() as s:
        root, _, issue, folder = await _catalog(s, tmp_path)
        path = _comic(
            folder,
            "loose.cbz",
            ci="<Number>3</Number>",
            mi='<IDS><ID source="Metron">101</ID></IDS>',
        )
        original = path.read_bytes()
        documents = original_documents(path)
        assert documents and set(documents) == {"ComicInfo.xml", "MetronInfo.xml"}
        row = await _unlinked(s, root, issue, path)
        row.match_confidence = MatchConfidence.HIGH
        row.storage_mode = storage
        row.page_count, issue.page_count = 2, 32
        row.original_metadata = documents
        row.file_hash, row.source_signature = None, {}
        await s.commit()
        fid, iid = row.id, issue.id

    async with factory() as s:
        await _assert_views(s, fid, iid, matched=False)
        revision = match_revision(await s.get(LibraryFile, fid))
        preview = await review_file(s, fid, revision, None)
        assert preview.ready and preview.issue.id == iid
        assert preview.selection.providers == ("Metron 101",)
        assert not s.dirty and not s.new and not s.deleted

    service = MatchingService(EventBus())
    async with factory() as s:
        await service.manual_match(s, fid, iid, revision=revision)
        await _assert_views(s, fid, iid, matched=True)
        await s.rollback()

    await engine.dispose()
    async with factory.begin() as s:
        await _assert_views(s, fid, iid, matched=False)
        assert (await s.get(LibraryFile, fid)).file_hash is None
        await service.manual_match(s, fid, iid, revision=revision)

    await engine.dispose()
    async with factory() as s:
        await _assert_views(s, fid, iid, matched=True)
        row = await s.get(LibraryFile, fid)
        assert row.has_comicinfo and row.page_count == 2
        assert (await s.get(Issue, iid)).page_count == 32
        assert row.issue_id == iid and row.storage_mode == storage
        assert row.file_hash == (
            hashlib.sha256(original).hexdigest()
            if storage == LibraryFileStorageMode.MANAGED
            else None
        )
        assert (
            await s.scalar(select(LibraryFile.original_metadata).where(LibraryFile.id == fid))
            == documents
        )
        assert await service.match_file(s, row) == MatchConfidence.MANUAL
        with pytest.raises(ValidationError, match="already matched"):
            await service.manual_match(s, fid, iid, revision=revision)
    assert path.read_bytes() == original


@pytest.mark.parametrize("change", ["provider", "download", "checksum", "disabled root"])
async def test_confirmation_rechecks_a_previously_ready_review(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        root, _, issue, folder = await _catalog(s, tmp_path)
        path = _comic(folder, "loose.cbz", mi='<IDS><ID source="Metron">101</ID></IDS>')
        file = await _unlinked(s, root, issue, path)
        await s.commit()
        fid, iid = file.id, issue.id
        revision = match_revision(file)
        assert (await review_file(s, fid, revision, iid)).ready
        if change == "provider":
            (await s.scalar(select(IssueExternalIdentity))).external_id = "102"
        elif change == "download":
            s.add(download(issue, DownloadState.POST_PROCESSING))
        elif change == "checksum":
            path.write_bytes(path.read_bytes().replace(b"cover", b"other"))
        else:
            root.enabled = False
        await s.commit()
    before = path.read_bytes()
    emitted = []
    bus = EventBus()
    bus.subscribe(FileMatched, emitted.append)
    async with factory.begin() as s:
        preview = await review_file(s, fid, revision, iid)
        assert preview.problem and not preview.ready
        with pytest.raises(ValidationError) as failure:
            await MatchingService(bus).manual_match(s, fid, iid, revision=revision)
        assert failure.value.message == preview.problem
    async with factory() as s:
        assert (await s.get(LibraryFile, fid)).issue_id is None
        assert (await s.get(Issue, iid)).status == IssueStatus.WANTED
        assert [item.id for item in await LibraryService.get_unmatched(s)] == [fid]
    assert not emitted and path.read_bytes() == before


@pytest.mark.parametrize("dependency", ["cover", "additional copy"])
async def test_unmatch_preserves_dependent_file_ownership(identity_probe_db, tmp_path, dependency):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        root, _, issue, folder = await _catalog(s, tmp_path)
        primary = _owned(root, issue, _comic(folder, "primary.cbz"))
        s.add(primary)
        await s.flush()
        fid, iid = primary.id, issue.id
        if dependency == "cover":
            cover = await s.scalar(
                select(IssueVariant).where(
                    IssueVariant.issue_id == iid, IssueVariant.variant_key == "primary"
                )
            )
            assert cover is not None
            s.add(
                LibraryFileVariant(
                    library_file_id=fid,
                    variant_id=cover.id,
                    placement=placement(primary),
                    evidence="a" * 64,
                    revision="b" * 32,
                )
            )
        else:
            other = _owned(root, issue, _comic(folder, "other.cbz", ci="<Number>3</Number>"))
            other.storage_mode = LibraryFileStorageMode.REFERENCED
            other.issue_id, other.copy_issue_id = None, iid
            s.add(other)
        await s.commit()

    async with factory.begin() as s:
        with pytest.raises(ValidationError, match="digital cover"):
            await MatchingService.unmatch_file(s, fid)
        if dependency == "additional copy":
            with pytest.raises(ValidationError, match="Unlink this additional"):
                await MatchingService.unmatch_file(s, other.id)

    async with factory() as s:
        assert (await s.get(Issue, iid)).status == IssueStatus.OWNED
        assert (await s.get(LibraryFile, fid)).issue_id == iid
        assert not await LibraryService.get_unmatched(s)
        if dependency == "cover":
            assert (
                await s.scalar(
                    select(LibraryFileVariant.variant_id).where(
                        LibraryFileVariant.library_file_id == fid
                    )
                )
                == cover.id
            )
        else:
            assert (await s.get(LibraryFile, other.id)).copy_issue_id == iid


async def test_parallel_picker_reads_batch_ownership_and_provider_queries(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    async with factory() as s:
        _, series, first, _ = await _catalog(s, tmp_path)
        first.status = IssueStatus.WANTED
        s.add_all(Issue(series_id=series.id, issue_number=n) for n in range(4, 44))
        s.add(download(first, DownloadState.FINALIZING))
        await s.commit()

    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement.split(None, 1)[0].upper())

    async def picker(limit):
        async with factory() as session:
            issues = list(await session.scalars(select(Issue).order_by(Issue.id).limit(limit)))
            details = await issue_details(session, series.id, issues)
            assert details[first.id].providers == ("Metron 101",)
            assert details[first.id].status == IssueStatus.DOWNLOADING
            assert not details[first.id].available
            assert sum(d.available for d in details.values()) == limit - 1
            assert not session.new and not session.dirty

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await picker(2)
        cost = len(statements)
        statements.clear()
        await asyncio.gather(*(picker(41) for _ in range(3)))
        assert set(statements) <= {"SELECT", "WITH"}
        assert len(statements) == 3 * cost
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

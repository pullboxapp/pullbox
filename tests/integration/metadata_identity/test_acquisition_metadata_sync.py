"""Acquisition must project the same library evidence as automatic synchronization."""

from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import delete, select

from pullbox.models import Issue, LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.direct_acquisition import DirectAcquisitionState
from pullbox.models.download import DownloadHistory
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_import_service import (
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from pullbox.services.metadata_issue_labels import read_labels
from tests.integration.metadata_identity.test_direct_pack_writer_boundary import (
    seed_two_member_pack,
)
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    direct_artifact,
    execute,
    no_global_sync,
)
from tests.integration.metadata_identity.test_download_discovery import job
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)
from tests.integration.metadata_identity.test_issue_embedded_arcs import stored_arcs, tracked_arc
from tests.integration.metadata_identity.test_manual_paired_metadata import paired_manual_writer
from tests.integration.metadata_identity.test_series_editor_contract import save

pytestmark = pytest.mark.usefixtures(
    no_global_sync.__name__, paired_download_setting.__name__, paired_manual_writer.__name__
)


async def inherit(factory, iid):
    async with factory.begin() as session:
        sid = (await session.get(Issue, iid)).series_id
        await session.merge(SystemConfig(key="metadata_sync_comics", value="false"))
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {"genres": {"action": "set", "value": "Horror\nCrime"}},
            }
        ),
    )
    await tracked_arc(factory, iid, "Test arc", position=2)


@pytest.mark.parametrize(
    "route", ["client", "direct", "pack", "direct-pack", "manual", "direct-cb7"]
)
async def test_acquired_copy_inherits_without_pinning(identity_probe_db, tmp_path, route):
    _, factory, _ = identity_probe_db
    if route == "pack":
        did, folder = await job(factory, tmp_path)
        source = folder / "Canonical series 008 (1992).cbz"
        async with factory() as session:
            iid = (await session.get(DownloadHistory, did)).issue_id
    elif route == "direct-pack":
        aid, artifact, (iid, _), source = await seed_two_member_pack(factory, tmp_path)
    elif route.startswith("direct"):
        aid, artifact, iid, source = await direct_artifact(
            factory, tmp_path, suffix=".cb7" if route == "direct-cb7" else ".cbz"
        )
    else:
        did, iid, source = await completed_download(factory, tmp_path, torrent=True)
    before = source.read_bytes()
    await inherit(factory, iid)
    if route.startswith("direct"):
        result = await execute(factory, tmp_path, aid, artifact)
        assert result.state == DirectAcquisitionState.COMPLETED, result
    elif route == "manual":
        async with factory.begin() as session:
            await session.execute(delete(DownloadHistory))
        async with factory() as session:
            prepared = await prepare_manual_issue_import(
                session, issue_id=iid, file_path=str(source), move_to_library=True
            )
            await execute_manual_issue_import(session, prepared)
            await session.commit()
    else:
        await drain(factory)
        async with factory() as session:
            download = await session.get(DownloadHistory, did)
            assert download.imported_at, download.error_message
    if route in {"client", "pack", "manual"}:
        assert source.read_bytes() == before
    async with factory() as session:
        file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        with ZipFile(file.file_path) as comic:
            ci = fromstring(comic.read("ComicInfo.xml"))
            mi = fromstring(comic.read("MetronInfo.xml"))
        assert ci.findtext("Genre") == "Horror, Crime"
        assert [g.text for g in mi.findall("Genres/Genre")] == ["Horror", "Crime"]
        assert ci.findtext("StoryArc") == mi.findtext("Arcs/Arc/Name") == "Test arc"
        assert ci.findtext("StoryArcNumber") == mi.findtext("Arcs/Arc/Number") == "2"
        assert not await read_labels(session, [iid], series=False)
        assert not await stored_arcs(factory, iid)
        again = await prepare_file_metadata(
            session, iid, automatic_pair=True, check_catalog_count=True
        )
        assert again.preview.ready and again.preview.unchanged, again.preview
        assert again.genre_projection and again.genre_projection.source == "series"
        assert again.arc_projection and again.arc_projection.inherited


async def test_queued_import_preserves_owner_and_projects_both_documents(
    identity_probe_db, tmp_path
):
    from pullbox.tasks.import_metadata_writing import write_imported_archive_metadata
    from tests.integration.metadata_identity.test_import_archive_publication import owned

    _, factory, _ = identity_probe_db
    async with owned(factory, tmp_path) as (path, original, plan, ids, _):
        before = original.read_bytes()
        iid = plan.target.binding.metadata.issues[0].local_id
        await inherit(factory, iid)
        assert await write_imported_archive_metadata(factory, ids[1], {})
        assert original.read_bytes() == before
        with ZipFile(path) as comic:
            ci = fromstring(comic.read("ComicInfo.xml"))
            mi = fromstring(comic.read("MetronInfo.xml"))
        assert ci.findtext("Genre") == "Horror, Crime"
        assert mi.findtext("Arcs/Arc/Name") == "Test arc"
        assert not await stored_arcs(factory, iid)


@pytest.mark.parametrize("changed", [False, True])
async def test_only_exact_initial_output_can_follow_later_changes(
    identity_probe_db, tmp_path, changed
):
    from uuid import uuid4

    from pullbox.services.issue_file_metadata import write_file_metadata
    from tests.integration.metadata_identity.test_issue_metadata_editor import (
        no_control,
        no_progress,
    )

    _, factory, _ = identity_probe_db
    await job(factory, tmp_path)
    async with factory() as session:
        iid = await session.scalar(select(Issue.id).where(Issue.issue_number == 8))
        sid = (await session.get(Issue, iid)).series_id
    await inherit(factory, iid)
    await drain(factory)
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"genres": {"action": "set", "value": "Mystery"}}}
        ),
    )
    async with factory.begin() as session:
        await session.merge(SystemConfig(key="metadata_sync_comics", value="true"))
        file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        if changed:
            from datetime import UTC, datetime
            from pathlib import Path

            with ZipFile(file.file_path, "a") as comic:
                comic.writestr("extras/note.txt", "externally modified")
            stat = Path(file.file_path).stat()
            file.file_size = stat.st_size
            file.file_modified_at = datetime.fromtimestamp(stat.st_mtime, UTC)
    async with factory() as session:
        prepared = await prepare_file_metadata(session, iid, automatic_pair=True)
    if changed:
        assert prepared.genre_projection is None
        return
    assert prepared.genre_projection.names == ("Mystery",)
    await write_file_metadata(
        factory,
        iid,
        prepared.preview.review_key,
        uuid4(),
        automatic_pair=True,
        limit=1000000,
        check_control=no_control,
        progress=no_progress,
    )
    with ZipFile(prepared.target.path) as comic:
        assert fromstring(comic.read("ComicInfo.xml")).findtext("Genre") == "Mystery"
        assert fromstring(comic.read("MetronInfo.xml")).findtext("Genres/Genre") == "Mystery"
    async with factory() as session:
        assert not await read_labels(session, [iid], series=False)


async def test_initial_projection_does_not_transfer_to_another_identity(
    identity_probe_db, tmp_path
):
    from dataclasses import replace

    from pullbox.services.acquisition_projection import prior_projection

    _, factory, _ = identity_probe_db
    did, _ = await job(factory, tmp_path)
    async with factory() as session:
        iid = (await session.get(DownloadHistory, did)).issue_id
    await inherit(factory, iid)
    await drain(factory)
    async with factory() as session:
        target = (await prepare_file_metadata(session, iid)).target
        assert await prior_projection(session, target)
        state = target.binding.metadata
        member = state.issues[0]
        assert member.identities
        for changed in (
            replace(member, claims=()),
            replace(member, values=member.values.model_copy(update={"issue_number_text": "99"})),
        ):
            binding = replace(target.binding, metadata=replace(state, issues=(changed,)))
            assert await prior_projection(session, replace(target, binding=binding)) is None


async def test_acquisition_preserves_protected_blank(identity_probe_db, tmp_path):
    from pullbox.services.issue_library_editor import save_issue_library
    from tests.integration.metadata_identity.test_issue_content_rating import read, review

    _, factory, _ = identity_probe_db
    did, iid, _ = await completed_download(factory, tmp_path, torrent=True)
    await inherit(factory, iid)
    saved = await read(factory, iid)
    async with factory.begin() as session:
        await save_issue_library(
            session, iid, review(saved, genres=dict(source="clear", protect=True))
        )
    await drain(factory)
    async with factory() as session:
        download = await session.get(DownloadHistory, did)
        assert download.imported_at, download.error_message
        with ZipFile(download.final_path) as comic:
            assert fromstring(comic.read("ComicInfo.xml")).find("Genre") is None
            assert fromstring(comic.read("MetronInfo.xml")).find("Genres") is None
    assert "genres" in (await read(factory, iid)).protected_fields

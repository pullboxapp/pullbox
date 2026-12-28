"""Mass Convert uses existing file decisions rather than an acquisition projection."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree

from pullbox.models import Issue, LibraryFile
from pullbox.models.library import FileFormat
from pullbox.utilities.base_executor import ItemResult
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
)
from tests.integration.metadata_identity.test_mass_paired_conversion import execute, prepare_mass


@pytest.mark.parametrize("fmt", [FileFormat.CBZ, FileFormat.CB7])
async def test_mass_sync_uses_verified_collection_even_without_library_flag(
    identity_probe_db, tmp_path, monkeypatch, fmt
):
    from pullbox.config import get_settings
    from tests.integration.metadata_identity.test_collection_title_sync import TITLE, classify

    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_CONVERSION_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    try:
        _, factory, _ = identity_probe_db
        executor, config, context, item, source, file_id, *_ = await prepare_mass(
            factory, tmp_path, fmt
        )
        original = source.read_bytes()
        await classify(factory)
        async with factory.begin() as session:
            file = await session.get(LibraryFile, file_id)
            issue = await session.get(Issue, file.issue_id)
            issue.title = TITLE
        result = await execute(executor, config, context, item)
        assert result.result is ItemResult.COMPLETED, result.error_message or result.warning_message
        assert Path(result.after_state["original_path"]).read_bytes() == original
        with ZipFile(result.after_state["path"]) as archive:
            ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
            mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Title") == mi.findtext("CollectionTitle") == TITLE
            assert mi.find("Stories") is None
            assert ci.findtext("PageCount") == mi.findtext("PageCount") == "1"
        async with factory() as session:
            saved = await session.get(Issue, file.issue_id)
            assert saved.title == TITLE and saved.description is None
    finally:
        get_settings.cache_clear()


@pytest.mark.usefixtures("paired_conversion_setting")
async def test_mass_sync_conflict_needs_review_without_publication(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    executor, config, context, item, source, file_id, *_ = await prepare_mass(factory, tmp_path)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, file_id)
        issue = await session.get(Issue, file.issue_id)
        issue.description = "Different library description"
    before = source.read_bytes(), source.stat().st_mtime_ns
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.SKIPPED
    assert result.after_state["outcome"] == "metadata_review"
    assert result.after_state["issue_id"] == file.issue_id
    assert "Edit metadata" in result.warning_message
    assert (source.read_bytes(), source.stat().st_mtime_ns) == before
    assert not source.with_suffix(".cbz").exists()


async def test_mass_sync_preserves_inheritance_on_the_next_refresh(identity_probe_db, tmp_path):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.metadata_issue_labels import read_labels
    from tests.integration.metadata_identity.test_acquisition_metadata_sync import inherit
    from tests.integration.metadata_identity.test_issue_embedded_arcs import stored_arcs

    _, factory, _ = identity_probe_db
    executor, config, context, item, _, file_id, *_ = await prepare_mass(factory, tmp_path)
    async with factory() as session:
        issue_id = (await session.get(LibraryFile, file_id)).issue_id
    await inherit(factory, issue_id)
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.COMPLETED, result.error_message or result.warning_message
    with ZipFile(result.after_state["path"]) as archive:
        ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
        mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
        assert ci.findtext("Genre") == "Horror, Crime"
        assert [g.text for g in mi.findall("Genres/Genre")] == ["Horror", "Crime"]
        assert ci.findtext("StoryArc") == mi.findtext("Arcs/Arc/Name") == "Test arc"
        assert ci.findtext("StoryArcNumber") == mi.findtext("Arcs/Arc/Number") == "2"
    assert not await stored_arcs(factory, issue_id)
    async with factory() as session:
        assert not await read_labels(session, [issue_id], series=False)
        again = await prepare_file_metadata(
            session, issue_id, check_catalog_count=True, automatic_pair=True
        )
        assert again.preview.ready and again.preview.unchanged, again.preview.changes
        assert again.genre_projection and again.genre_projection.source == "series"
        assert again.arc_projection and again.arc_projection.inherited

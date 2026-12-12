"""Collection titles and manga volume labels describe one edition, not its parent."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import (
    edit,
    no_control,
    no_progress,
)
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source


async def test_library_edition_labels_preserve_xml_choice_and_custom_volume(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<SeriesGroup>City</SeriesGroup><Manga>YesAndRightToLeft</Manga>",
            mi_extra="<CollectionTitle>The City &amp; Beyond</CollectionTitle>"
            "<MangaVolume>006-A</MangaVolume>",
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
        initial = await read(factory, issue)
        assert initial.values["collection_title"] == initial.values["manga_volume"] == ""
        async with factory() as session:
            previewed = (
                await prepare_file_metadata(session, issue, editor=review(initial))
            ).preview
        field = next(f for f in previewed.editor_fields if f.key == "issue.collection_title")
        option = next(o for o in field.options if o.source == "MetronInfo.xml")
        assert option.value == "The City & Beyond" and option.proof
        draft = review(
            initial,
            collection_title=dict(
                source="custom",
                value=option.value,
                protect=True,
                selection=dict(source=option.source, proof=option.proof),
            ),
            manga_volume=dict(source="custom", value="007-B", protect=False),
        )
        async with factory.begin() as session:
            await save_issue_library(session, issue, draft)
        saved = await read(factory, issue)
        assert saved.source_labels["collection_title"] == "MetronInfo.xml"
        assert saved.source_labels["manga_volume"] == "Custom"
        assert (
            "collection_title" in saved.protected_fields
            and "manga_volume" not in saved.protected_fields
        )
        async with factory() as session:
            row = await session.get(Issue, issue)
            assert (row.collection_title, row.manga_volume) == (option.value, "007-B")
            assert row.issue_number_text == "50-X"
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        file_edit = review(
            saved,
            collection_title=dict(source="clear", protect=True),
            manga_volume=dict(source="custom", value="008.5", protect=False),
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=file_edit)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=file_edit,
        )
        after = await read(factory, issue)
        assert (
            after.values["collection_title"] == "" and "collection_title" in after.protected_fields
        )
        assert (
            after.values["manga_volume"] == "008.5" and "manga_volume" not in after.protected_fields
        )
        ci, mi = documents(path)
        assert mi.find("CollectionTitle") is None and mi.findtext("MangaVolume") == "008.5"
        assert ci.findtext("Manga") == "YesAndRightToLeft" and ci.findtext("SeriesGroup") == "City"
        assert ci.findtext("Number") == mi.findtext("Number") == "50-X"


async def test_edition_labels_are_independent_and_metron_only(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        ci_fields = "<SeriesGroup>City</SeriesGroup><Manga>Unknown</Manga>"
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=ci_fields,
            mi_extra="<CollectionTitle>The City &amp; Beyond</CollectionTitle>"
            "<MangaVolume>006-A</MangaVolume>",
        )
        original = path.read_bytes()
        result = await preview(factory, issue)
        assert result.ready
        rows = {r.key: r for r in result.editor_fields}
        for field, value in (("collection_title", "The City & Beyond"), ("manga_volume", "006-A")):
            assert f"issue.{field}" in rows
            row = rows[f"issue.{field}"]
            assert row.editable and row.differs
            assert {o.source: o.value for o in row.options} == {
                "library": "",
                "MetronInfo.xml": value,
            }
            with pytest.raises(IssueMetadataEditError, match=r"MetronInfo.xml only"):
                await preview(factory, issue, {field: {"source": "ComicInfo.xml"}})
        changes = {
            "collection_title": {"source": "MetronInfo.xml"},
            "manga_volume": {"source": "custom", "value": "007-B"},
        }
        assert (await preview(factory, issue, changes)).ready and path.read_bytes() == original
        await edit(factory, issue, changes)
        ci, mi = documents(path)
        assert ci.find("CollectionTitle") is ci.find("MangaVolume") is None
        assert ci.findtext("Manga") == "Unknown" and ci.findtext("SeriesGroup") == "City"
        assert (
            mi.findtext("MangaVolume") == "007-B"
            and mi.findtext("CollectionTitle") == "The City & Beyond"
        )
        assert mi.findtext("Number") == ci.findtext("Number") == "50-X"
        assert mi.findtext("Series/Name") == "Example" and mi.find("Series").get("id") == "12"
        assert mi.findtext("IDS/ID") == "42"
        async with factory() as session:
            stored = await session.get(Issue, issue)
            assert (stored.collection_title, stored.manga_volume) == ("The City & Beyond", "007-B")
            assert (
                await session.execute(select(Series.title, Issue.issue_number_text).join(Issue))
            ).one() == ("Example", "50-X")
        saved = await preview(factory, issue)
        assert saved.ready and all(
            r.overridden and not r.differs
            for r in saved.editor_fields
            if r.key in {"issue.collection_title", "issue.manga_volume"}
        )
        await edit(factory, issue, {"collection_title": {"source": "clear"}})
        mi = documents(path)[1]
        assert mi.find("CollectionTitle") is None and mi.findtext("MangaVolume") == "007-B"
        await source(factory, plan, path, "", "", ci_extra=ci_fields)
        drift = await preview(factory, issue)
        assert not drift.ready and any(
            c.key == "xml.MangaVolume" and "MetronInfo.xml" in c.note for c in drift.conflicts
        )
        await edit(factory, issue, {"manga_volume": {"source": "library"}})
        assert documents(path)[1].findtext("MangaVolume") == "007-B"
        sig = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino
        assert (
            await edit(factory, issue, {"manga_volume": {"source": "reset"}}) == "override_released"
        )
        assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == sig


async def test_annotated_edition_text_is_preserved_during_other_corrections(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            mi_extra="<CollectionTitle>Part <!--ordinal-->III</CollectionTitle>",
        )
        before = path.read_bytes()
        report = await preview(factory, issue)
        rows = {r.key: r for r in report.editor_fields}
        assert report.ready and "issue.collection_title" in rows
        assert (
            not rows["issue.collection_title"].editable
            and "annotation" in rows["issue.collection_title"].reason
        )
        with pytest.raises(IssueMetadataEditError, match="read-only"):
            await preview(factory, issue, {"collection_title": {"source": "clear"}})
        for value in ("1\n2", " " * 2, "x" * 4097, "cv_issue_id:123"):
            with pytest.raises(IssueMetadataEditError):
                await preview(
                    factory, issue, {"manga_volume": {"source": "custom", "value": value}}
                )
        assert path.read_bytes() == before
        await edit(factory, issue, {"manga_volume": {"source": "custom", "value": "001.5"}})
        with ZipFile(path) as archive:
            assert b"<CollectionTitle>Part <!--ordinal-->III</CollectionTitle>" in archive.read(
                "MetronInfo.xml"
            )
        assert documents(path)[1].findtext("MangaVolume") == "001.5"

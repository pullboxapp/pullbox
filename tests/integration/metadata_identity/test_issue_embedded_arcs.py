"""Editing arc tags on an issue must not edit the tracked reading list."""

from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import (
    edit,
    no_control,
    no_progress,
)
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)


async def stored_arcs(factory, issue):
    async with factory() as session:
        return (
            await session.execute(
                text(
                    "SELECT position,name,arc_position FROM issue_arc_references "
                    "WHERE issue_id=:id ORDER BY position"
                ),
                {"id": issue},
            )
        ).all()


async def tracked_arc(factory, issue, name="Seven The Hard Way", *, position=1, **flags):
    from pullbox.models.story_arc import StoryArcResolutionState

    async with factory.begin() as session:
        arc = StoryArc(name=name, normalized_name=name.casefold())
        session.add(arc)
        await session.flush()
        other_position = 2 if position == 1 else 1
        session.add_all(
            [
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issue,
                    sequence_number=position,
                    source_ordinal=position,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                    **flags,
                ),
                IssueStoryArc(
                    story_arc_id=arc.id,
                    sequence_number=other_position,
                    source_ordinal=other_position,
                ),
            ]
        )
        return arc.id


async def test_confirmed_chapters_are_dynamic_but_issue_edits_are_descriptive(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    await tracked_arc(factory, issue)
    await tracked_arc(factory, issue, "Pending", evidence={"catalog_review_required": True})
    saved = await read(factory, issue)
    assert saved.structured["story_arcs"] == [{"name": "Seven The Hard Way", "position": 1}]
    assert saved.arc_totals == {"Seven The Hard Way": 2}
    assert await stored_arcs(factory, issue) == []
    async with factory.begin() as session:
        edited = await save_issue_library(
            session,
            issue,
            review(
                saved,
                story_arcs=dict(
                    source="custom", value=[{"name": "My notes", "position": 4}], protect=False
                ),
            ),
        )
    assert edited.structured["story_arcs"] == [{"name": "My notes", "position": 4}]
    async with factory.begin() as session:
        cleared = await save_issue_library(
            session, issue, review(edited, story_arcs=dict(source="clear", protect=True))
        )
        assert "story_arcs" not in cleared.structured
        assert (
            await session.scalars(
                select(IssueStoryArc.sequence_number).where(IssueStoryArc.issue_id == issue)
            )
        ).all() == [1, 1]


async def test_sync_tracked_arc_to_both_files_and_update_only_own_projection(
    identity_probe_db, tmp_path
):
    from pullbox.models.config import SystemConfig
    from pullbox.services.metadata_sync import pair_review_reason

    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        session.add(SystemConfig(key="metadata_sync_comics", value="true"))
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        arc_id = await tracked_arc(factory, issue)
        await tracked_arc(factory, issue, "Another event", position=2)
        for name in ("Seven The Hard Way", "Updated arc"):
            async with factory() as session:
                previewed = await prepare_file_metadata(session, issue, automatic_pair=True)
            assert previewed.preview.ready
            assert not pair_review_reason(previewed), previewed.preview.changes
            assert previewed.arc_projection.entries[0].name == name
            await write_file_metadata(
                factory,
                issue,
                previewed.preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                automatic_pair=True,
            )
            with ZipFile(path) as archive:
                ci = ET.fromstring(archive.read("ComicInfo.xml"))
                mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("StoryArc") == f"{name}, Another event"
            assert ci.findtext("StoryArcNumber") == "1, 2"
            assert [
                (node.findtext("Name"), node.findtext("Number")) for node in mi.findall("Arcs/Arc")
            ] == [(name, "1"), ("Another event", "2")]
            assert ci.find("AlternateSeries") is None
            assert not await stored_arcs(factory, issue)
            async with factory.begin() as session:
                arc = await session.get(StoryArc, arc_id)
                arc.name = "Updated arc"


async def test_series_projection_keeps_crossover_and_rechecks_chapters(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        legacy = (
            "<AlternateSeries>Old event</AlternateSeries>"
            "<AlternateNumber>003-B</AlternateNumber><AlternateCount>18</AlternateCount>"
        )
        await source(factory, plan, path, "", "", ci_extra=legacy)
        arc_id = await tracked_arc(factory, issue)
        before = path.read_bytes()
        fields = frozenset({"genres", "story_arcs"})
        async with factory() as session:
            previewed = await prepare_file_metadata(session, issue, propagation_fields=fields)
        assert previewed.arc_projection.inherited
        async with factory.begin() as session:
            arc = await session.get(StoryArc, arc_id)
            arc.name = "New reading list title"

        async def publish(key):
            await write_file_metadata(
                factory,
                issue,
                key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                propagation_fields=fields,
            )

        with pytest.raises(ArchivePublicationError, match="approval_changed"):
            await publish(previewed.preview.review_key)
        assert path.read_bytes() == before
        async with factory() as session:
            updated = await prepare_file_metadata(session, issue, propagation_fields=fields)
        await publish(updated.preview.review_key)
        with ZipFile(path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
        assert ci.findtext("StoryArc") == mi.findtext("Arcs/Arc/Name") == "New reading list title"
        assert ci.findtext("AlternateSeries") == "Old event"
        assert ci.findtext("AlternateNumber") == "003-B"
        assert ci.findtext("AlternateCount") == "18"
        assert not await stored_arcs(factory, issue)


async def test_never_adopt_unverified_native_arc_tags(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await tracked_arc(factory, issue)
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<StoryArc>Original</StoryArc>",
            mi_extra='<Arcs><Arc id="4"><Name>Original</Name></Arc></Arcs>',
        )
        async with factory() as session:
            synced = await prepare_file_metadata(session, issue, automatic_pair=True)
        assert not synced.arc_projection
        assert not any("Arc" in change.field for change in synced.preview.changes)
        assert not await stored_arcs(factory, issue)


async def test_embedded_arc_order_is_not_the_chapter_position(identity_probe_db):
    _, factory, _ = identity_probe_db
    series, issue, data = await seed(factory)
    initial = await read(factory, issue)
    pairs = [dict(name="Main", position=None), dict(name="Event", position=9999999999)]
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(initial, story_arcs=dict(source="custom", value=pairs, protect=False)),
        )
    assert await stored_arcs(factory, issue) == [(0, "Main", None), (1, "Event", 9999999999)]
    pairs.reverse()
    pairs[0]["position"] = 4
    current = await read(factory, issue)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(current, story_arcs=dict(source="custom", value=pairs, protect=True)),
        )
        assert not await session.scalar(
            select(IssueStoryArc.issue_id).where(IssueStoryArc.issue_id == issue)
        )
    async with factory() as session:
        assert await refresh_series_from_sources(
            session, series, registry=refresh_registry(RefreshAdapter(data))
        )
        await session.commit()
    saved = await read(factory, issue)
    assert saved.structured["story_arcs"] == pairs
    assert "story_arcs" in saved.protected_fields
    assert await stored_arcs(factory, issue) == [(0, "Event", 4), (1, "Main", None)]
    with pytest.raises(IntegrityError):
        async with factory.begin() as session:
            await session.execute(
                text("UPDATE issue_arc_references SET arc_position=0 WHERE issue_id=:id"),
                {"id": issue},
            )
    async with factory.begin() as session:
        await save_issue_library(
            session, issue, review(saved, story_arcs=dict(source="clear", protect=True))
        )
    assert await stored_arcs(factory, issue) == []
    cleared = await read(factory, issue)
    assert "story_arcs" not in cleared.structured and "story_arcs" in cleared.protected_fields


async def test_changed_arc_position_does_not_silently_overwrite_review(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    initial = await read(factory, issue)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(
                initial,
                story_arcs=dict(
                    source="custom", value=[dict(name="Event", position=3)], protect=False
                ),
            ),
        )
        await session.execute(
            text("UPDATE issue_arc_references SET arc_position=2 WHERE issue_id=:id"), {"id": issue}
        )
    with pytest.raises(ValueError, match="Embedded story arcs changed"):
        await read(factory, issue)


async def test_edit_arc_pairs_preserves_ids_pages_and_tracked_order(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as session:
            arc = StoryArc(name="Keep", normalized_name="keep")
            session.add(arc)
            await session.flush()
            session.add(
                IssueStoryArc(
                    story_arc_id=arc.id, issue_id=issue, sequence_number=6, source_ordinal=6
                )
            )
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<StoryArc>Old, Keep</StoryArc><StoryArcNumber>1, 6</StoryArcNumber>",
            mi_extra='<Arcs><Arc id="12"><Name>Old</Name><Number>1</Number></Arc>'
            '<Arc id="15"><Name>Keep</Name><Number>6</Number></Arc></Arcs>',
        )
        initial = await preview(factory, issue)
        assert any(f.key == "issue.story_arcs" and f.editable for f in initial.editor_fields)
        original = path.read_bytes()
        pairs = [{"name": "Keep", "position": 3}, {"name": "New | Side story", "position": None}]
        custom = {"story_arcs": {"source": "custom", "value": pairs}}
        assert (await preview(factory, issue, custom)).ready
        assert path.read_bytes() == original
        await edit(factory, issue, custom)
        assert await stored_arcs(factory, issue) == [(0, "Keep", 3), (1, "New | Side story", None)]
        with ZipFile(path) as z:
            ci = ET.fromstring(z.read("ComicInfo.xml"))
            mi = ET.fromstring(z.read("MetronInfo.xml"))
            assert ci.findtext("StoryArc") == "Keep, New | Side story"
            assert ci.find("StoryArcNumber") is None
            assert [
                (a.findtext("Name"), a.findtext("Number"), a.get("id"))
                for a in mi.findall("Arcs/Arc")
            ] == [("Keep", "3", "15"), ("New | Side story", None, None)]
            assert z.read("page.jpg") == b"page bytes"
        saved = next(
            f for f in (await preview(factory, issue)).editor_fields if f.key == "issue.story_arcs"
        )
        assert saved.overridden and not saved.differs
        pairs[1]["position"] = 1
        await edit(factory, issue, custom)
        with ZipFile(path) as z:
            assert ET.fromstring(z.read("ComicInfo.xml")).findtext("StoryArcNumber") == "3, 1"
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<StoryArc>External</StoryArc>",
            mi_extra="<Arcs><Arc><Name>External</Name></Arc></Arcs>",
        )
        external = path.read_bytes()
        unrelated = await preview(
            factory, issue, {"title": {"source": "custom", "value": "New title"}}
        )
        assert not unrelated.ready and any(c.key == "xml.StoryArc" for c in unrelated.conflicts)
        assert path.read_bytes() == external
        await edit(factory, issue, {"story_arcs": {"source": "clear"}})
        with ZipFile(path) as z:
            assert ET.fromstring(z.read("MetronInfo.xml")).find("Arcs") is None
            assert ET.fromstring(z.read("ComicInfo.xml")).find("StoryArc") is None
        signature = path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns
        assert (
            await edit(factory, issue, {"story_arcs": {"source": "reset"}}) == "override_released"
        )
        assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == signature
        async with factory() as session:
            assert (
                await session.execute(
                    select(StoryArc.name, IssueStoryArc.sequence_number).join(
                        IssueStoryArc, StoryArc.id == IssueStoryArc.story_arc_id
                    )
                )
            ).all() == [("Keep", 6)]


@pytest.mark.parametrize("numbers", ["3", "3,,5"])
async def test_malformed_arc_list_is_reviewable_and_conflicting_ids_are_never_guessed(
    identity_probe_db, tmp_path, numbers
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
            ci_extra=f"<StoryArc>One, Two</StoryArc><StoryArcNumber>{numbers}</StoryArcNumber>",
            mi_extra='<Arcs><Arc id="4"><Name>One</Name><Number>2</Number></Arc></Arcs>',
        )
        before = path.read_bytes()
        async with factory() as session:
            with pytest.raises(ArchiveMetadataRenderError, match="unsupported_content"):
                await prepare_file_metadata(session, issue)
        report = await preview(factory, issue)
        field = next(f for f in report.editor_fields if f.key == "issue.story_arcs")
        assert not report.ready and any(
            o.source == "ComicInfo.xml" and not o.selectable for o in field.options
        )
        assert path.read_bytes() == before
        await edit(factory, issue, {"story_arcs": {"source": "MetronInfo.xml"}})
        with ZipFile(path) as z:
            assert ET.fromstring(z.read("ComicInfo.xml")).findtext("StoryArcNumber") == "2"
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<StoryArc>One</StoryArc>",
            mi_extra='<Arcs><Arc id="4"><Name>One</Name></Arc>'
            '<Arc id="6"><Name>One</Name></Arc></Arcs>',
        )
        before = path.read_bytes()
        with pytest.raises(ArchiveMetadataRenderError, match="ambiguous"):
            await preview(factory, issue, {"story_arcs": {"source": "ComicInfo.xml"}})
        assert path.read_bytes() == before


async def test_id_only_change_invalidates_arc_approval(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id

        async def replace(resource_id):
            await source(
                factory,
                plan,
                path,
                "",
                "",
                ci_extra="<StoryArc>One</StoryArc>",
                mi_extra=f'<Arcs><Arc id="{resource_id}"><Name>One</Name></Arc></Arcs>',
            )

        edits = {"story_arcs": {"source": "custom", "value": [{"name": "One", "position": 7}]}}
        await replace(10)
        previewed = await preview(factory, issue, edits)
        await replace(11)
        before = path.read_bytes()
        with pytest.raises(ArchivePublicationError, match="approval_changed"):
            await write_file_metadata(
                factory,
                issue,
                previewed.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=IssueMetadataEditorReview.model_validate({"edits": edits}),
            )
        assert path.read_bytes() == before
        await edit(factory, issue, edits)
        with ZipFile(path) as z:
            assert ET.fromstring(z.read("MetronInfo.xml")).find("Arcs/Arc").get("id") == "11"

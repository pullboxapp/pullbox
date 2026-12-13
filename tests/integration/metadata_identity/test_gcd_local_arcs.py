"""Real local arc reads feed the existing atomic saver on both app databases."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, Series, StoryArc, StoryArcExternalIdentity
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.story_arc import IssueStoryArc
from pullbox.services.metadata_arc_catalog import fetch_source_arc_catalog
from pullbox.services.metadata_arc_commands import catalog_writer
from tests.unit.test_gcd_local_arcs import arc_dump, registry
from tests.unit.test_story_arc_catalog import _root


async def preview(path):
    return await fetch_source_arc_catalog(
        await registry(path), Source.GCD_LOCAL, "4", source_revision=1
    )


async def test_arc_publication_add_and_refresh_preserve_reviewed_order(identity_probe_db, tmp_path):
    from pullbox.schemas.story_arc_editor import ArcEditorPatch
    from pullbox.services.metadata_arc_refresh import read_arc_refresh_state
    from pullbox.services.story_arc_metadata_editor import arc_metadata_editor

    _, factory, _ = identity_probe_db
    path = arc_dump(tmp_path / "gcd.db")
    library = tmp_path / "comics"
    library.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_story_arc ADD COLUMN year_first_published INTEGER;
            ALTER TABLE gcd_story_arc ADD COLUMN year_first_published_uncertain INTEGER;
            UPDATE gcd_story_arc SET year_first_published=2006,year_first_published_uncertain=0,
              sort_name='War, Civil',notes='Printed separately' WHERE id=4;
        """)
    async with factory.begin() as session:
        root_id = (await _root(session, library)).id
        session.add(MetadataSourceConfig(source="gcd_local", enabled=True, priority=4, revision=1))
    first = await preview(path)
    service = catalog_writer(first)
    async with factory.begin() as session:
        arc = await service.add(
            session, first, ordered_issue_provider_ids=["11", "10", "15"], library_root_id=root_id
        )
        arc_id = arc.id
    facts = dict(
        sort_title="War, Civil",
        language="en",
        year_first_published=2006,
        year_first_published_uncertain=False,
        disambiguation="Marvel",
        arc_notes="Printed separately",
    )
    async with factory.begin() as session:
        arc = await session.get(StoryArc, arc_id)
        state = (await read_arc_refresh_state(session, arc_id)).entity
        for k, v in facts.items():
            assert (
                getattr(arc, k)
                == getattr(state.values, k)
                == getattr(state.baseline.values, k)
                == v
            )
            assert (
                next(o for o in state.baseline.origins if o.field == k).source is Source.GCD_LOCAL
            )
        edited = await arc_metadata_editor(
            session,
            arc_id,
            ArcEditorPatch(
                expected_revision=arc.revision,
                description="Local description",
                protection={"description": True},
            ),
        )
        assert set(edited.source_labels) == {"title", "description", "publisher"}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE gcd_story_arc SET year_first_published=2007, "
            "year_first_published_uncertain=NULL, notes='New note' WHERE id=4"
        )
    updated = await preview(path)
    async with factory.begin() as session:
        await service.refresh(session, arc_id, updated, expected_revision=edited.revision)
    async with factory() as session:
        arc = await session.get(StoryArc, arc_id)
        state = (await read_arc_refresh_state(session, arc_id)).entity
        assert arc.year_first_published == 2007 and arc.year_first_published_uncertain is None
        assert state.baseline.values.year_first_published_uncertain is None
        assert not any(o.field == "year_first_published_uncertain" for o in state.baseline.origins)
        assert arc.arc_notes == "New note" and arc.description == "Local description"
        assert list(
            await session.scalars(
                select(IssueStoryArc.source_issue_id).order_by(IssueStoryArc.sequence_number)
            )
        ) == ["11", "10", "15"]
    assert not list(library.iterdir())


async def test_unnumbered_gcd_chapters_keep_order_without_adopting_library_issues(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    path = arc_dump(tmp_path / "gcd.db")
    library = tmp_path / "comics"
    library.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET number='[nn]' WHERE id IN (10,11)")
    async with factory.begin() as session:
        root_id = (await _root(session, library)).id
        session.add(MetadataSourceConfig(source="gcd_local", enabled=True, priority=4, revision=1))
    snapshot = await preview(path)
    service = catalog_writer(snapshot)
    async with factory.begin() as session:
        arc = await service.add(
            session,
            snapshot,
            ordered_issue_provider_ids=["11", "15", "10"],
            skipped_issue_provider_ids=["10"],
            library_root_id=root_id,
            monitored=True,
            search_missing=True,
        )
        arc_id, revision = arc.id, arc.revision

    async def check_saved(session):
        rows = list(
            await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
        )
        assert [row.source_issue_id for row in rows] == ["11", "15", "10"]
        for row in (rows[0], rows[2]):
            assert (
                row.source_ordinal
                == snapshot.metadata.issue_provider_ids.index(row.source_issue_id) + 1
            )
            assert row.source_issue_number_text == "[nn]" and row.issue_id is None
            assert row.resolution_state.value == (
                "skipped" if row.source_issue_id == "10" else "missing"
            )
            assert not row.sync_eligible and row.resolution_method is None
        assert rows[1].issue_id is not None
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1
        assert await session.scalar(select(func.count()).select_from(Series)) == 1
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 1

    async with factory() as session:
        await check_saved(session)
    # A later number is not permission to seed or link an unresolved chapter.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET number='8' WHERE id=11")
    updated = await preview(path)
    async with factory.begin() as session:
        delta = await service.preview_refresh(session, arc_id, updated)
        assert not delta.added_issue_provider_ids and not delta.removed_issue_provider_ids
        await service.refresh(session, arc_id, updated, expected_revision=revision)
        await check_saved(session)
    assert not list(library.iterdir())


@pytest.mark.parametrize("rollback", [False, True])
async def test_gcd_arc_add_is_atomic_native_graph_not_comicvine_adoption(
    identity_probe_db, tmp_path, rollback
):
    _, factory, _ = identity_probe_db
    path = arc_dump(tmp_path / "gcd.db")
    library = tmp_path / "comics"
    library.mkdir()
    async with factory.begin() as session:
        root = await _root(session, library)
        root_id = root.id
        session.add(
            MetadataSourceConfig(
                source=Source.GCD_LOCAL.value, enabled=True, priority=4, revision=1
            )
        )
        other = Series(title="Unrelated CV series", sort_title="Other", comicvine_id=2999)
        session.add(other)
        await session.flush()
        session.add(Issue(series_id=other.id, issue_number=1, comicvine_id=10))
    snapshot = await preview(path)
    service = catalog_writer(snapshot)
    async with factory() as session:
        arc = await service.add(
            session,
            snapshot,
            ordered_issue_provider_ids=["11", "10", "15"],
            library_root_id=root_id,
        )
        arc_id = arc.id
        if rollback:
            await session.rollback()
        else:
            await session.commit()
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == (
            1 if rollback else 3
        )
        assert await session.scalar(select(func.count()).select_from(Issue)) == (
            1 if rollback else 4
        )
        assert await session.scalar(select(func.count()).select_from(StoryArc)) == (
            0 if rollback else 1
        )
        for model, count in (
            (SeriesExternalIdentity, 2),
            (IssueExternalIdentity, 3),
            (StoryArcExternalIdentity, 1),
        ):
            records = list(await session.scalars(select(model)))
            assert len(records) == (0 if rollback else count)
            assert all(
                (row.source if model is StoryArcExternalIdentity else row.identity_namespace)
                == "gcd"
                for row in records
            )
        if not rollback:
            assert (await session.get(StoryArc, arc_id)).comicvine_id is None
            assert await service.find_existing(session, ["4"]) == {"4": arc_id}
            members = list(
                await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
            )
            assert [row.source_issue_id for row in members] == ["11", "10", "15"]
            for member in members:
                assert (await session.get(Issue, member.issue_id)).comicvine_id is None
    assert not list(library.iterdir())


@pytest.mark.parametrize("unnumbered", [False, True])
async def test_gcd_arc_refresh_requires_review_and_preserves_removed_members(
    identity_probe_db, tmp_path, unnumbered
):
    _, factory, _ = identity_probe_db
    path = arc_dump(tmp_path / "gcd.db")
    library = tmp_path / "comics"
    library.mkdir()
    async with factory.begin() as session:
        root = await _root(session, library)
        root_id = root.id
        session.add(
            MetadataSourceConfig(
                source=Source.GCD_LOCAL.value, enabled=True, priority=4, revision=1
            )
        )
    snapshot = await preview(path)
    service = catalog_writer(snapshot)
    async with factory.begin() as session:
        arc = await service.add(
            session,
            snapshot,
            ordered_issue_provider_ids=["11", "10", "15"],
            library_root_id=root_id,
        )
        arc_id, revision = arc.id, arc.revision
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM gcd_story_story_arc WHERE story_id=205")
        db.execute("INSERT INTO gcd_story VALUES (208,12,19,0)")
        db.execute("INSERT INTO gcd_story_story_arc VALUES (7,208,4)")
        if unnumbered:
            db.execute("UPDATE gcd_issue SET number='[nn]' WHERE id=12")
    updated = await preview(path)
    async with factory.begin() as session:
        delta = await service.preview_refresh(session, arc_id, updated)
        assert delta.added_issue_provider_ids == ("12",)
        assert delta.removed_issue_provider_ids == ("11",)
        result = await service.refresh(session, arc_id, updated, expected_revision=revision)
        assert len(result.added_membership_ids) == 1
        rows = list(
            await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
        )
        assert [row.source_issue_id for row in rows] == ["11", "10", "15", "12"]
        assert (
            rows[-1].sync_eligible is False and rows[-1].evidence["catalog_review_required"] is True
        )
        assert (rows[-1].issue_id is None) == unnumbered
        assert await session.scalar(select(func.count()).select_from(Issue)) == (
            3 if unnumbered else 4
        )
    assert not list(library.iterdir())

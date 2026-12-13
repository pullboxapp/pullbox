"""Only explicit GCD story links can describe an indexed story."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import (
    Issue,
    IssueArcReference,
    IssueContent,
    IssueStoryArc,
    IssueTitleEntry,
    StoryArc,
    StoryArcReaderBookmark,
)
from pullbox.providers.metadata.gcd_local_contents import read_contents
from tests.integration.metadata_identity.test_issue_contents import (
    catalog,
    records,
    refresh,
    registry,
)
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


def references(path):
    catalog(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        ALTER TABLE gcd_story ADD COLUMN reprint_notes TEXT;
        UPDATE gcd_story SET reprint_notes='Possibly from an earlier edition.' WHERE id=103;
        CREATE TABLE gcd_story_arc(id INTEGER PRIMARY KEY, name TEXT, disambiguation TEXT,
                                   deleted INTEGER);
        CREATE TABLE gcd_story_story_arc(id INTEGER PRIMARY KEY,story_id INTEGER,
                                         storyarc_id INTEGER);
        INSERT INTO gcd_story_arc VALUES (4,'Civil War','',0),(5,'Civil War','Other',0);
        INSERT INTO gcd_story_story_arc VALUES (9,101,4),(10,101,5),(11,104,4),(12,105,4);
        CREATE TABLE gcd_reprint(id INTEGER PRIMARY KEY,origin_issue_id INTEGER,origin_id INTEGER,
                                 target_issue_id INTEGER,target_id INTEGER,notes TEXT);
        INSERT INTO gcd_reprint VALUES
            (21,11,105,9000,101,'With new colors'),(22,9000,101,12,NULL,''),
            (23,9000,102,11,105,''),(24,15,NULL,9000,102,'Cover only'),
            (25,9000,NULL,11,105,''),(26,9000,104,11,105,''),(27,11,105,12,NULL,'');
        """)
    return path


async def links(factory):
    from pullbox.models import ContentArcReference, ContentReprint

    async with factory() as session:
        arcs = (
            await session.execute(
                select(IssueContent.external_id, ContentArcReference)
                .join_from(IssueContent, ContentArcReference)
                .order_by(ContentArcReference.arc_external_id)
            )
        ).all()
        reprints = (
            await session.execute(
                select(IssueContent.external_id, ContentReprint)
                .join_from(IssueContent, ContentReprint)
                .order_by(ContentReprint.external_id)
            )
        ).all()
    return arcs, reprints


async def library(factory):
    async with factory() as session:
        return [
            await session.scalar(select(func.count()).select_from(table))
            for table in (
                Issue,
                IssueArcReference,
                IssueTitleEntry,
                StoryArc,
                IssueStoryArc,
                StoryArcReaderBookmark,
            )
        ]


async def test_verified_refresh_keeps_directions_and_issue_only_endpoints(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = references(tmp_path / "gcd.db")
    before = await library(factory)
    source = await registry(path)
    ordinary = await source.issue(Source.GCD_LOCAL, "9000")
    assert ordinary.data.indexed_contents is None
    await refresh(factory, issue_id, path, commit=False)
    assert not await records(factory)
    await refresh(factory, issue_id, path)
    stories = await records(factory)
    assert stories[2].reprint_notes == "Possibly from an earlier edition."
    arcs, reprints = await links(factory)
    assert [(s, a.arc_external_id, a.name, a.disambiguation) for s, a in arcs] == [
        ("101", "4", "Civil War", None),
        ("101", "5", "Civil War", "Other"),
    ]
    assert [
        (
            s,
            r.external_id,
            r.direction,
            r.related_issue_external_id,
            r.related_story_external_id,
            r.notes,
        )
        for s, r in reprints
    ] == [
        ("101", "21", "origin", "11", "105", "With new colors"),
        ("101", "22", "destination", "12", None, None),
        ("102", "23", "destination", "11", "105", None),
        ("102", "24", "origin", "15", None, "Cover only"),
    ]
    await refresh(factory, issue_id, path)
    assert [r.id for _, r in arcs + reprints] == [
        r.id for group in await links(factory) for _, r in group
    ]
    assert await library(factory) == before


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE gcd_reprint SET target_issue_id=11 WHERE id=21",
        "UPDATE gcd_reprint SET origin_issue_id=12 WHERE id=21",
        "UPDATE gcd_reprint SET origin_id=101,origin_issue_id=9000 WHERE id=21",
        "UPDATE gcd_reprint SET origin_id=104,origin_issue_id=9000 WHERE id=21",
        "UPDATE gcd_reprint SET origin_id=9999 WHERE id=21",
        "UPDATE gcd_reprint SET origin_issue_id=14,origin_id=NULL WHERE id=21",
        "UPDATE gcd_reprint SET notes='Prefix'||char(0)||'tail' WHERE id=21",
        "DROP TABLE gcd_reprint",
        """WITH RECURSIVE n(x) AS (VALUES(100) UNION ALL SELECT x+1 FROM n WHERE x<228)
       INSERT INTO gcd_reprint SELECT x,11,105,9000,101,'' FROM n""",
    ],
)
def test_invalid_origins_do_not_create_false_links_or_block_other_evidence(tmp_path, mutation):
    path = references(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(mutation)
        story = read_contents(db, 9000)[1]
        assert not any(r.direction == "origin" for r in story.reprints)
        assert len(story.arc_references) == 2


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM gcd_story_story_arc WHERE id=10",
        "UPDATE gcd_story_arc SET deleted=1 WHERE id=5",
        "UPDATE gcd_story_story_arc SET storyarc_id=999 WHERE id=10",
        "UPDATE gcd_story_story_arc SET storyarc_id=4 WHERE id=10",
        "UPDATE gcd_story_arc SET name=printf('%-256s','long') WHERE id=5",
        "DROP TABLE gcd_story_arc",
    ],
)
async def test_incomplete_arcs_or_retargeted_reprints_preserve_prior_evidence(
    identity_probe_db, tmp_path, mutation
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = references(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_story_arc SET name='Partial' WHERE id=4")
        db.execute(mutation)
        db.execute("UPDATE gcd_reprint SET origin_id=NULL,origin_issue_id=12 WHERE id=21")
        db.execute("UPDATE gcd_reprint SET notes='Updated' WHERE id=22")
        db.execute("UPDATE gcd_story SET reprint_notes=''")
    await refresh(factory, issue_id, path)
    arcs, reprints = await links(factory)
    assert [a.name for _, a in arcs] == ["Civil War", "Civil War"]
    assert reprints[0][1].related_story_external_id == "105"
    assert reprints[1][1].notes == "Updated"
    assert (await records(factory))[2].reprint_notes == "Possibly from an earlier edition."


async def test_issue_only_link_gains_exact_story_without_losing_its_notes(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = references(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    _, before = await links(factory)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO gcd_story(id,issue_id,deleted) VALUES(106,15,0)")
        db.execute("UPDATE gcd_reprint SET origin_id=106,notes='' WHERE id=24")
    await refresh(factory, issue_id, path)
    _, after = await links(factory)
    updated = after[-1][1]
    assert updated.id == before[-1][1].id
    assert updated.notes == "Cover only"
    assert updated.related_story_external_id == "106"


def test_story_index_uses_issue_lookup_even_with_a_deleted_index(tmp_path):
    path = references(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE INDEX by_deleted ON gcd_story(deleted)")
        statements = []
        db.set_trace_callback(statements.append)
        assert read_contents(db, 9000)
        query = next(q for q in statements if "FROM gcd_story LEFT OUTER JOIN gcd_story_type" in q)
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("by_issue" in step for step in plan), plan


def test_reads_links_in_three_batches_and_preserves_explicit_same_issue_links(tmp_path):
    path = references(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("INSERT INTO gcd_reprint VALUES(28,9000,101,9000,103,'Detail')")
        statements = []
        db.set_trace_callback(statements.append)
        entries = read_contents(db, 9000)
        assert [
            (e.external_id, r.direction)
            for e in entries
            for r in e.reprints
            if r.external_id == "28"
        ] == [("101", "destination"), ("103", "origin")]
        assert sum("FROM gcd_reprint " in q for q in statements) == 2
        assert sum("FROM gcd_story_story_arc " in q for q in statements) == 1

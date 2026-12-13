"""One catalog occurrence is not a new library issue or an issue-level summary."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.schemas.metadata_sources import SourceCapability
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.api.test_gcd_local import gcd_dump
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_metadata_discovery import registration, runtime


def catalog(path):
    gcd_dump(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        UPDATE gcd_issue SET id=9000,number='1' WHERE id=10;
        CREATE TABLE gcd_story_type (id INTEGER PRIMARY KEY, name TEXT);
        INSERT INTO gcd_story_type VALUES (6,'cover'),(19,'comic story'),(10,'illustration');
        CREATE TABLE gcd_story (
            id INTEGER PRIMARY KEY, issue_id INTEGER, sequence_number INTEGER,
            type_id INTEGER, title TEXT, title_inferred INTEGER, page_count NUMERIC,
            page_count_uncertain INTEGER, feature TEXT, synopsis TEXT, first_line TEXT,
            job_number TEXT, notes TEXT, deleted INTEGER DEFAULT 0);
        CREATE INDEX by_issue ON gcd_story (issue_id);
        INSERT INTO gcd_story VALUES
            (102,9000,0,6,'',0,1,0,'','','','','',0),
            (101,9000,1,19,'Interlude',1,2.125,1,'Hero','Story summary','First','001','Note',0),
            (103,9000,2,10,'Interlude',0,NULL,0,'','','','','',0),
            (104,9000,3,19,'Deleted',0,2,0,'','','','','',1),
            (105,11,1,19,'Wrong issue',0,3,0,'','','','','',0);
        """)
    return path


async def registry(path):
    source = Source.GCD_LOCAL
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    return MetadataSourceRegistry(
        [runtime(source, revision=1)],
        gcd_api_enabled=False,
        factories={source: registration(adapter, capabilities=list(SourceCapability))},
    )


async def refresh(factory, issue_id, path, *, commit=True):
    sources = await registry(path)
    async with factory() as session:
        result = await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=sources
        )
        assert not result.outcomes
        if commit:
            await session.commit()
        else:
            await session.rollback()


async def records(factory):
    from pullbox.models import IssueContent

    async with factory() as session:
        return (
            await session.scalars(
                select(IssueContent).order_by(
                    IssueContent.sequence_number, IssueContent.external_id
                )
            )
        ).all()


async def test_issue_contents_only_on_verified_single_issue_refresh(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    async with factory() as session:
        original_ids = (await session.scalars(select(Issue.id).order_by(Issue.id))).all()
    read = await (await registry(path)).issue(Source.GCD_LOCAL, "9000")
    assert read.data is not None and read.data.indexed_contents is None
    await refresh(factory, issue_id, path, commit=False)
    assert not await records(factory)
    await refresh(factory, issue_id, path)
    rows = await records(factory)
    assert [(c.external_id, c.content_type, c.title) for c in rows] == [
        ("102", "cover", None),
        ("101", "comic story", "Interlude"),
        ("103", "illustration", "Interlude"),
    ]
    assert all(
        (c.issue_id, c.source, c.issue_external_id, c.series_external_id)
        == (issue_id, "gcd_local", "9000", "2999")
        for c in rows
    )
    story = rows[1]
    assert (
        story.page_count_thousandths == 2125 and story.page_count_uncertain and story.title_inferred
    )
    assert (story.feature, story.synopsis, story.first_line, story.job_number, story.notes) == (
        "Hero",
        "Story summary",
        "First",
        "001",
        "Note",
    )
    assert rows[2].page_count_thousandths is None and not rows[2].title_inferred
    async with factory() as session:
        assert (await session.scalars(select(Issue.id).order_by(Issue.id))).all() == original_ids
        assert (await session.get(Issue, issue_id)).description != "Story summary"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE gcd_story SET title='Corrected',synopsis='',sequence_number=4 WHERE id=101"
        )
    await refresh(factory, issue_id, path)
    updated = await records(factory)
    assert len(updated) == 3 and updated[-1].id == story.id
    assert updated[-1].title == "Corrected" and updated[-1].synopsis == "Story summary"


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM gcd_story WHERE id=101",
        "DELETE FROM gcd_story_type WHERE id=19",
        "UPDATE gcd_story SET page_count=1.2345 WHERE id=101",
        "UPDATE gcd_story SET title=printf('%-256s','Misleading') || 'tail' WHERE id=101",
        "UPDATE gcd_story SET title='Prefix' || char(0) || 'tail' WHERE id=101",
        "UPDATE gcd_story SET title_inferred=2 WHERE id=101",
        "UPDATE gcd_story SET sequence_number=1 WHERE id=103",
        "DROP TABLE gcd_story_type",
        """WITH RECURSIVE n(x) AS (VALUES(4) UNION ALL SELECT x+1 FROM n WHERE x<=260)
        INSERT INTO gcd_story(id,issue_id,sequence_number,type_id,
                              title_inferred,page_count_uncertain)
        SELECT x+1000,9000,x,19,0,0 FROM n""",
    ],
)
async def test_incomplete_or_ambiguous_index_never_replaces_saved_contents(
    identity_probe_db, tmp_path, mutation
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    before = await records(factory)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_story SET title='Partial' WHERE id=102")
        db.execute(mutation)
    await refresh(factory, issue_id, path)
    assert [(c.id, c.title) for c in await records(factory)] == [(c.id, c.title) for c in before]


async def test_wrong_parent_cannot_write_any_contents(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET series_id=3001 WHERE id=9000")
    with pytest.raises(ValueError, match="parent"):
        await refresh(factory, issue_id, path)
    assert not await records(factory)

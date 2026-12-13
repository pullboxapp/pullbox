"""A credited alias is not a new person, and an appearance is not an issue tag."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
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


def appearances(path):
    catalog(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        ALTER TABLE gcd_story ADD COLUMN characters TEXT;
        UPDATE gcd_story SET characters='Lee [cameo]; Nobody?' WHERE id=103;
        CREATE TABLE gcd_character(id INTEGER PRIMARY KEY, disambiguation TEXT, deleted INT);
        CREATE TABLE gcd_character_name_detail(id INTEGER PRIMARY KEY, name TEXT,
                                              character_id INT, deleted INT);
        CREATE TABLE gcd_character_role(id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE gcd_story_character(id INTEGER PRIMARY KEY, story_id INT, character_id INT,
            role_id INT, universe_id INT, is_flashback INT, is_origin INT, is_death INT,
            notes TEXT, deleted INT);
        INSERT INTO gcd_character VALUES (60,'first',0),(61,'second',0);
        INSERT INTO gcd_character_name_detail VALUES (6,'Lee',60,0),(7,'Lee',61,0);
        INSERT INTO gcd_character_role VALUES (3,'featured');
        INSERT INTO gcd_story_character VALUES
            (1,101,6,3,70,1,0,0,'Earlier',0),(2,101,6,3,70,0,1,1,'',0),
            (3,102,7,NULL,NULL,0,0,0,'',0),(4,101,7,3,70,0,0,1,'Deleted',1),
            (5,104,6,3,70,0,0,0,'',0),(6,105,6,3,70,0,0,0,'',0);
        CREATE TABLE gcd_group(id INTEGER PRIMARY KEY, disambiguation TEXT, deleted INT);
        CREATE TABLE gcd_group_name_detail(id INTEGER PRIMARY KEY,name TEXT,
                                           group_id INT,deleted INT);
        CREATE TABLE gcd_group_character(id INTEGER PRIMARY KEY,story_id INT,
                                      group_name_id INT, universe_id INT, notes TEXT,deleted INT);
        INSERT INTO gcd_group VALUES(80,'',0);
        INSERT INTO gcd_group_name_detail VALUES(8,'Watch',80,0);
        INSERT INTO gcd_group_character VALUES(1,101,8,70,'Original',0);
        CREATE TABLE gcd_universe(id INTEGER PRIMARY KEY,name TEXT,designation TEXT,deleted INT);
        CREATE TABLE gcd_story_universe(id INTEGER PRIMARY KEY,story_id INT,universe_id INT);
        INSERT INTO gcd_universe VALUES(70,'World','Earth-2',0);
        INSERT INTO gcd_story_universe VALUES(1,101,70);
        """)
    return path


async def saved(factory):
    from pullbox.models import ContentAppearance, IssueContent

    async with factory() as session:
        return (
            await session.execute(
                select(IssueContent.external_id, ContentAppearance)
                .join_from(IssueContent, ContentAppearance)
                .order_by(
                    IssueContent.external_id, ContentAppearance.kind, ContentAppearance.position
                )
            )
        ).all()


async def test_verified_refresh_preserves_repeated_appearances_and_literal_evidence(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = appearances(tmp_path / "gcd.db")
    ordinary = await (await registry(path)).issue(Source.GCD_LOCAL, "9000")
    assert ordinary.data.indexed_contents is None
    await refresh(factory, issue_id, path, commit=False)
    assert not await records(factory)
    await refresh(factory, issue_id, path)
    assert (await records(factory))[2].cast_text == "Lee [cameo]; Nobody?"
    result = await saved(factory)
    assert [
        (story, a.kind, a.external_id, a.resource_external_id, a.name) for story, a in result
    ] == [
        ("101", "characters", "1", "60", "Lee"),
        ("101", "characters", "2", "60", "Lee"),
        ("101", "teams", "1", "80", "Watch"),
        ("101", "universes", "1", "70", "World"),
        ("102", "characters", "3", "61", "Lee"),
    ]
    first, second, team, world, cover = (a for _, a in result)
    assert (first.name_external_id, first.disambiguation, first.role, first.role_external_id) == (
        "6",
        "first",
        "featured",
        "3",
    )
    assert first.is_flashback and not first.is_origin and first.notes == "Earlier"
    assert second.is_origin and second.is_death and not second.is_flashback
    assert team.universe_external_id == first.universe_external_id == "70"
    assert team.name_external_id == "8" and world.designation == "Earth-2"
    assert cover.role is None and cover.universe_external_id is None
    await refresh(factory, issue_id, path)
    assert [a.id for _, a in result] == [a.id for _, a in await saved(factory)]


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM gcd_story_character WHERE id=2",
        "UPDATE gcd_story_character SET character_id=7 WHERE id=2",
        "UPDATE gcd_story_character SET is_death=9 WHERE id=2",
        "DELETE FROM gcd_character_role",
        "UPDATE gcd_character SET deleted=1 WHERE id=60",
        "UPDATE gcd_character_name_detail SET name='bad'||char(0)||'text' WHERE id=6",
        "ALTER TABLE gcd_story_character DROP COLUMN is_origin",
        """WITH RECURSIVE n(x) AS (VALUES(20) UNION ALL SELECT x+1 FROM n WHERE x<148)
       INSERT INTO gcd_story_character SELECT x,101,6,3,70,0,0,0,'',0 FROM n""",
    ],
)
async def test_partial_cast_never_replaces_a_saved_list_or_blocks_other_lists(
    identity_probe_db, tmp_path, mutation
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = appearances(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_story_character SET notes='Changed' WHERE id=1")
        db.execute("UPDATE gcd_group_name_detail SET name='Guard'")
        db.execute("UPDATE gcd_story SET characters=''")
        db.execute(mutation)
    await refresh(factory, issue_id, path)
    current = await saved(factory)
    assert len(current) == 5
    assert current[0][1].notes == "Earlier" and current[2][1].name == "Guard"
    assert (await records(factory))[2].cast_text == "Lee [cameo]; Nobody?"


async def test_only_an_explicit_story_location_can_be_stored(identity_probe_db, tmp_path):
    from pullbox.schemas.metadata_sources import IndexedAppearance
    from pullbox.services.metadata_content_appearances import save_content_appearances

    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    assert not await saved(factory)
    story = (await records(factory))[1]
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        entry = read_contents(db, 9000)[1]
    explicit = IndexedAppearance(
        kind="locations", external_id="1", resource_external_id="45", name="Paris"
    )
    async with factory() as session:
        await save_content_appearances(
            session, {story.id: entry.model_copy(update={"appearances": (explicit,)})}
        )
        await session.commit()
    await refresh(factory, issue_id, path)
    assert [(key, a.kind, a.name) for key, a in await saved(factory)] == [
        ("101", "locations", "Paris")
    ]
